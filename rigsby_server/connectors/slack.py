"""Slack through the profile's own Slack app (an agent app), with Slack's Web API.

The app has three tokens; they live on the profile's laptops (client connector_keys.py) and never on
the server:

    user token  xoxp-  finds people and channels, and sends messages as the user (DMs too)
    bot token   xoxb-  the Rigsby app's own voice: sends when there is no user token
    app token   xapp-  Socket Mode, so the user can talk to Rigsby in Slack (client slack_agent.py);
                       it stays on the laptop, the server never sees it

A run borrows the user and bot tokens (runs.py), keeps them only in memory, and never puts them in a
step, a log or an error. The model only fills in fields: a lookup query, or a recipient ID and the
text. Rigsby makes the requests, and a send counts as done only when Slack confirms it posted to
that recipient.
"""

from __future__ import annotations

from typing import Any

import httpx

from rigsby_core.connectors import valid_slack_token
from rigsby_core.models.task import StepResult

API = "https://slack.com/api/"
TIMEOUT = 20.0
MAX_PAGES = 10
MAX_MATCHES = 8


class SlackError(Exception):
    pass


def with_signoff(text: str, signoff: str) -> str:
    signoff = signoff.strip()
    if not signoff or text.rstrip().endswith(signoff):
        return text
    return f"{text.rstrip()}\n\n{signoff}"


def _explain(error: str, needed: str = "") -> str:
    match error:
        case "invalid_auth" | "not_authed" | "token_revoked" | "account_inactive":
            return "Slack rejected the token; set them again with `rigsby slack setup`"
        case "missing_scope":
            return (f"the Slack app is missing the {needed or 'needed'} scope; add it under OAuth & Permissions, "
                    "reinstall the app, then `rigsby slack setup`")
        case "channel_not_found" | "user_not_found":
            return "no such person or channel (look them up again)"
        case "not_in_channel" | "is_archived" | "restricted_action":
            return f"you can't post there ({error})"
        case "ratelimited":
            return "Slack is rate-limiting; try again in a minute"
        case _:
            return f"Slack said {error or 'no'}"


class SlackConnector:
    def __init__(self, user_token: str = "", bot_token: str = "", signoff: str = "",
                 transport: httpx.BaseTransport | None = None):
        self.user_token = user_token
        self.bot_token = bot_token
        self.signoff = signoff
        self.http = httpx.Client(base_url=API, timeout=TIMEOUT, transport=transport, follow_redirects=False)
        self._people: list[dict[str, Any]] | None = None
        self._channels: list[dict[str, Any]] | None = None

    @classmethod
    def from_keys(cls, keys: Any, transport: httpx.BaseTransport | None = None) -> "SlackConnector | None":
        """From what a laptop lent ({"user_token", "bot_token", "signoff"}); None without a usable token."""
        if not isinstance(keys, dict):
            return None
        user = keys.get("user_token") if valid_slack_token(keys.get("user_token"), "xoxp-") else ""
        bot = keys.get("bot_token") if valid_slack_token(keys.get("bot_token"), "xoxb-") else ""
        if not (user or bot):
            return None
        return cls(user.strip() if user else "", bot.strip() if bot else "",
                   signoff=str(keys.get("signoff") or "")[:200], transport=transport)

    @property
    def as_user(self) -> bool:
        return bool(self.user_token)

    def final_text(self, to: str, text: str) -> str:
        """The text exactly as it will be sent (with the sign-off, if any)."""
        return with_signoff(text, self.signoff)

    def close(self) -> None:
        self.http.close()

    # --- the Web API -------------------------------------------------------------------------

    def _call(self, method: str, token: str, **params: Any) -> dict[str, Any]:
        try:
            res = self.http.post(method, headers={"Authorization": f"Bearer {token}"}, json=params)
        except httpx.TimeoutException as e:
            raise TimeoutError("Slack did not answer in time") from e
        except httpx.HTTPError as e:   # never str(e)
            raise SlackError(f"couldn't reach Slack ({type(e).__name__})") from e
        if res.status_code == 429:
            raise SlackError(_explain("ratelimited"))
        try:
            data = res.json()
        except ValueError as e:
            raise SlackError(f"unexpected answer from Slack (HTTP {res.status_code})") from e
        if not data.get("ok"):
            raise SlackError(_explain(str(data.get("error") or ""), str(data.get("needed") or "")))
        return data

    def _pages(self, method: str, key: str, token: str, **params: Any) -> list[dict[str, Any]]:
        out, cursor = [], ""
        for _ in range(MAX_PAGES):
            data = self._call(method, token, limit=200, **params, **({"cursor": cursor} if cursor else {}))
            out += [item for item in data.get(key) or [] if isinstance(item, dict)]
            cursor = str((data.get("response_metadata") or {}).get("next_cursor") or "")
            if not cursor:
                break
        return out

    # --- actions -----------------------------------------------------------------------------

    def lookup(self, query: str) -> StepResult:
        token = self.user_token or self.bot_token
        try:
            if self._people is None:
                self._people = [u for u in self._pages("users.list", "members", token)
                                if not u.get("deleted") and not u.get("is_bot") and u.get("id") != "USLACKBOT"]
            if self._channels is None:
                self._channels = self._pages("conversations.list", "channels", token,
                                             types="public_channel,private_channel", exclude_archived=True)
        except (SlackError, TimeoutError) as e:
            return StepResult(False, f"Slack lookup failed: {e}")
        words = [w for w in query.lower().lstrip("#@").split() if w]
        matches = []
        for u in self._people:
            profile = u.get("profile") or {}
            names = " ".join(str(v) for v in (u.get("name"), u.get("real_name"), profile.get("display_name"),
                                              profile.get("real_name")) if v).lower()
            if words and all(w in names for w in words):
                detail = ", ".join(str(v) for v in (profile.get("title"), f"@{u.get('name')}") if v)
                matches.append(f"{profile.get('real_name') or u.get('real_name') or u.get('name')} "
                               f"(person, {detail}) id={u['id']}")
        for c in self._channels:
            name = str(c.get("name") or "").lower()
            if words and all(w in name for w in words):
                member = "" if c.get("is_member") else ", you're not a member"
                matches.append(f"#{c.get('name')} (channel{member}) id={c['id']}")
        if not matches:
            return StepResult(True, f"No Slack match for '{query}'.")
        return StepResult(True, f"Slack matches for '{query}': " + "; ".join(matches[:MAX_MATCHES]))

    def send(self, to: str, text: str) -> StepResult:
        """Never retried: a failed or unclear send is reported, not repeated."""
        token = self.user_token or self.bot_token
        to = to.strip()
        try:
            channel = to
            if to[:1] in ("U", "W"):   # a person: their direct message with you
                channel = str((self._call("conversations.open", token, users=to).get("channel") or {}).get("id") or "")
                if not channel:
                    return StepResult(False, "Slack message NOT sent: Slack didn't open the direct message.")
        except (SlackError, TimeoutError) as e:
            return StepResult(False, f"Slack message NOT sent: {e}")
        try:
            data = self._call("chat.postMessage", token, channel=channel, text=text)
        except TimeoutError:
            return StepResult(False, "Slack did not answer in time; the message MAY have been sent. "
                                     "Do not send it again; tell the user to check Slack.")
        except SlackError as e:
            return StepResult(False, f"Slack message NOT sent: {e}")
        if data.get("channel") != channel or not data.get("ts"):
            return StepResult(False, "Slack's answer doesn't confirm where the message went; tell the user to "
                                     "check Slack. Do not send it again.")
        who = "as you" if self.as_user else "as the Rigsby app"
        return StepResult(True, f"Slack message sent to {to} {who}.")
