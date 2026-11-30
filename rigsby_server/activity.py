"""A public, redacted activity log of the Rigsby server.

The static page at the server's root (deploy/activity/index.html, served by nginx) polls
`GET /activity.json` and shows lines such as "Laptop asked the phone to lock" or "Claude chose the
next step: tap".

Redaction is by construction: every line is built from fixed phrases in this file, chosen by the
*kind* of event (a request method, a phone command path, an action type, a task status). Nothing
from a request's content is ever copied in: no objective or prompt, typed text, app or package name,
coordinates, screen content, Slack or GitHub names, answers, summaries, error messages, device
names, key ids or IP addresses. Unknown kinds fall back to a generic phrase.

Kept in memory only (the last MAX_EVENTS); it starts empty when the server restarts.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

MAX_EVENTS = 300
REPEAT_WINDOW_S = 30.0

PHONE_COMMANDS = {
    "/device/info": "read the device info",
    "/device/lock_state": "check whether it is locked",
    "/device/unlock": "unlock",
    "/device/lock": "lock",
    "/screen/capture": "take a screenshot",
    "/ui/tree": "read the screen",
    "/input/tap": "tap",
    "/input/swipe": "swipe",
    "/input/double_tap": "double-tap",
    "/input/back": "go back",
    "/input/home": "go home",
    "/input/notifications": "show its notifications",
    "/input/text": "type text",
    "/app/list": "list its apps",
    "/app/launch": "open an app",
    "/memory/state": "check its copy of the memory",
    "/memory/bundle": "send its memory history",
    "/memory/apply": "update its copy of the memory",
    "/memory/read": "read the memory",
    "/clipboard/set": "update its clipboard",
    "/clipboard/outbox": "send its clipboard",
    "/clipboard/sent": "say where its clipboard went",
}

ACTIONS = {
    "tap": "tap", "long_press": "long-press", "tap_element": "tap", "double_tap": "double-tap",
    "lock_phone": "lock the phone", "swipe": "swipe", "scroll": "scroll", "type_text": "type text",
    "back": "go back", "home": "go home", "launch_app": "open an app", "find_app": "find an app",
    "wait": "wait", "ask_user": "ask the user", "wait_for_user": "wait for the user", "remember": "save a note",
    "slack_lookup": "look something up in Slack", "slack_send": "send a Slack message",
    "github_repos": "check GitHub", "github_workflows": "check GitHub", "github_runs": "check GitHub",
    "github_run_workflow": "start a GitHub workflow",
    "atlas_stats": "ask Atlas", "atlas_area": "ask Atlas", "atlas_roads_near": "ask Atlas",
    "atlas_routes": "ask Atlas", "atlas_plan": "plan a route with Atlas", "atlas_navigate": "start navigation",
    "atlas_navigation_stop": "stop navigation",
    "done": "finish", "fail": "give up",
}

LAPTOP_REQUESTS = {
    "run.start": "started a run",
    "run.cancel": "stopped the run",
    "runs.list": "looked at the run history",
    "runs.sync": "synced its run history",
    "runs.get": "looked at a past run",
    "runs.screenshot": "looked at a past run",
}
# Frequent polling, not worth a line: status, run.status. phone.call is logged by the phone command.

RUN_SOURCES = {"cli": "from the terminal", "voice": "by voice", "portal": "from the portal", "trigger": "from a trigger",
               "phone_message": "to show a new message",
               "room_request": "for someone's request in a room"}

RUN_ENDINGS = {
    "completed": "finished",
    "failed": "failed",
    "cancelled": "was stopped",
    "step_limit_reached": "hit its step limit",
}


class Activity:
    def __init__(self, max_events: int = MAX_EVENTS) -> None:
        self._lock = threading.Lock()
        self._events: deque[dict[str, Any]] = deque(maxlen=max_events)
        self._seq = 0
        self.boot = int(time.time() * 1000)  # changes on restart, so pages know the counter started over

    def add(self, actor: str, text: str) -> None:
        now = round(time.time(), 1)
        with self._lock:
            self._seq += 1
            last = self._events[-1] if self._events else None
            if last is not None and last["actor"] == actor and last["text"] == text and now - last["t"] < REPEAT_WINDOW_S:
                # The same thing again right away (e.g. reading the screen twice): one line with a count.
                # It is re-sent with a new seq, so pages polling with ?after= see the update.
                self._events.pop()
                last = {**last, "seq": self._seq, "t": now, "count": last.get("count", 1) + 1}
                self._events.append(last)
                return
            self._events.append({"seq": self._seq, "t": now, "actor": actor, "text": text})

    def since(self, after: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            return [e for e in self._events if e["seq"] > after]

    # --- typed helpers: the only way callers describe events ------------------------------------

    def connected(self, role: str) -> None:
        self.add(_role(role), "connected")

    def disconnected(self, role: str) -> None:
        self.add(_role(role), "disconnected")

    def refused(self, role: str) -> None:
        self.add("Server", f"refused a {_role(role).lower()} connection (failed authentication)")

    def signed_in(self, role: str) -> None:
        self.add(_role(role), "signed in with an emailed code")

    def sign_in_refused(self, role: str) -> None:
        self.add("Server", f"refused a {_role(role).lower()} sign-in (wrong code)")

    def memory_synced(self, how: str) -> None:
        self.add("Server", "synced the memory between devices" + (" (merged)" if how == "merged" else ""))

    def room_synced(self) -> None:
        self.add("Server", "synced a room's shared notes between its members")

    def clipboard_shared(self, actor: str) -> None:
        self.add(actor, "shared its clipboard with the other devices")

    def job_handed(self, actor: str) -> None:
        self.add(actor, "handed a Claude Code job to a laptop")

    def job_finished(self, status: str) -> None:
        self.add("Laptop", f"finished a Claude Code job ({status})")

    def memory_conflict(self) -> None:
        self.add("Server", "found a memory conflict for the user to resolve")

    def laptop_request(self, method: str, params: dict[str, Any] | None = None) -> None:
        text = LAPTOP_REQUESTS.get(method)
        if text is None:
            return
        if method == "run.start":
            source = RUN_SOURCES.get(str((params or {}).get("source") or ""))
            text = f"{text} {source}" if source else text
        self.add("Laptop", text)

    def phone_command(self, actor: str, path: str, ok: bool) -> None:
        verb = PHONE_COMMANDS.get(path, "run a command")
        self.add(actor, f"asked the phone to {verb}" + ("" if ok else " (it failed)"))

    def decision(self, action_type: str) -> None:
        self.add("Claude", f"chose the next step: {ACTIONS.get(action_type, 'act')}")

    def approval_asked(self, device: str = "laptop") -> None:
        self.add("Rigsby", f"asked the {device} for approval")

    def approval_answered(self, approved: bool, device: str = "laptop") -> None:
        self.add(device.capitalize(), "approved" if approved else "declined, or did not answer")

    def question_asked(self, device: str = "laptop") -> None:
        self.add("Rigsby", f"asked the {device} a question")

    def question_answered(self, answered: bool, device: str = "laptop") -> None:
        self.add(device.capitalize(), "answered" if answered else "did not answer")

    def run_started(self) -> None:
        self.add("Rigsby", "started working on a request, using Claude")

    def run_finished(self, status: str, steps: int, seconds: float) -> None:
        ending = RUN_ENDINGS.get(status, "ended")
        self.add("Rigsby", f"run {ending} after {steps} step{'s' if steps != 1 else ''} ({_duration(seconds)})")


def _role(role: str) -> str:
    return {"phone": "Phone", "laptop": "Laptop"}.get(role, "Device")


def _duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    return f"{seconds} s" if seconds < 90 else f"{round(seconds / 60)} min"


class LoggedPhone:
    """A Connection to the phone that records each command (kind only) under `actor`."""

    def __init__(self, link, activity: Activity, actor: str):
        self.link = link
        self.activity = activity
        self.actor = actor

    def call(self, path: str, payload: dict[str, Any] | None = None, **kwargs) -> Any:
        try:
            result = self.link.call(path, payload, **kwargs)
        except Exception:
            self.activity.phone_command(self.actor, path, ok=False)
            raise
        self.activity.phone_command(self.actor, path, ok=True)
        return result

    def health(self) -> dict[str, Any]:
        return self.link.health()

    def close(self) -> None:
        pass
