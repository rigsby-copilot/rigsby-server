"""Slack through incoming webhooks that the profile set up on its own laptops.

A webhook (https://hooks.slack.com/services/…) posts to the one channel it was made for, so the
profile names each one (`rigsby slack add team URL`) and the agent posts with `slack_send` to a name.
The URLs are secrets. They live on the profile's laptops (client connector_keys.py), never on the
server: a run asks the laptops for them (runs.py) and keeps them only in memory while it runs. They
never appear in a step, a log or an error message.
"""

from __future__ import annotations

from typing import Any

import httpx

from rigsby_core.connectors import MAX_WEBHOOKS, slack_name as clean_name, valid_slack_name, valid_slack_webhook
from rigsby_core.models.task import StepResult

TIMEOUT = 20.0


def with_signoff(text: str, signoff: str) -> str:
    signoff = signoff.strip()
    if not signoff or text.rstrip().endswith(signoff):
        return text
    return f"{text.rstrip()}\n\n{signoff}"


class SlackConnector:
    def __init__(self, webhooks: dict[str, str], signoff: str = "", transport: httpx.BaseTransport | None = None):
        self.webhooks = webhooks
        self.signoff = signoff
        self.http = httpx.Client(timeout=TIMEOUT, transport=transport, follow_redirects=False)

    @classmethod
    def from_keys(cls, keys: Any, transport: httpx.BaseTransport | None = None) -> "SlackConnector | None":
        """From what a laptop sent ({"webhooks": {name: url}, "signoff"}); None if there is no usable webhook."""
        if not isinstance(keys, dict) or not isinstance(keys.get("webhooks"), dict):
            return None
        hooks = {}
        for name, url in list(keys["webhooks"].items())[:MAX_WEBHOOKS]:
            name = clean_name(name)
            if valid_slack_name(name) and valid_slack_webhook(url):
                hooks[name] = url.strip()
        if not hooks:
            return None
        return cls(hooks, signoff=str(keys.get("signoff") or "")[:200], transport=transport)

    @property
    def names(self) -> list[str]:
        return sorted(self.webhooks)

    def final_text(self, to: str, text: str) -> str:
        """The text exactly as it will be posted (with the sign-off, if any)."""
        return with_signoff(text, self.signoff)

    def close(self) -> None:
        self.http.close()

    def send(self, to: str, text: str) -> StepResult:
        """Never retried: a failed or unclear post is reported, not repeated."""
        name = clean_name(to)
        url = self.webhooks.get(name)
        if url is None:
            return StepResult(False, f"Slack message NOT sent: there is no Slack channel called '{to}'. "
                                     f"The user's channels: {', '.join(self.names)}.")
        try:
            res = self.http.post(url, json={"text": text})
        except httpx.TimeoutException:
            return StepResult(False, "Slack did not answer in time; the message MAY have been posted. "
                                     "Do not send it again; tell the user to check Slack.")
        except httpx.HTTPError as e:   # never str(e): it may contain the webhook URL
            return StepResult(False, f"Slack message NOT sent: couldn't reach Slack ({type(e).__name__}).")
        if res.status_code == 200:
            return StepResult(True, f"Slack message posted to {name}.")
        reason = res.text.strip()[:80] if res.headers.get("content-type", "").startswith("text/") else ""
        if res.status_code in (403, 404, 410):
            why = "the webhook was removed or revoked in Slack; the user can add a new one with `rigsby slack add`"
        else:
            why = f"Slack answered {res.status_code}" + (f" ({reason})" if reason else "")
        return StepResult(False, f"Slack message NOT sent to {name}: {why}.")
