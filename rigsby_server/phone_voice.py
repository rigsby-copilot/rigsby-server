"""Voice commands spoken on the phone: the same runs a laptop starts with push-to-talk.

The phone transcribes on the device and keeps the text; like the shared clipboard, it nudges the
server, which fetches the text with a sealed command and starts a run (runs.py). The run is shown on
the laptops as usual, and the phone hears how it ended.

    phone  -> server   {"type": "event", "name": "voice"}
    server -> phone    /voice/outbox                     -> {text}
                       /voice/started {run_id} | {error}
                       /voice/finished {run_id, status, summary}

Approvals and questions in a run go to the laptops (laptops.RemoteUI), as for any run.
"""

from __future__ import annotations

import logging
from typing import Any

from rigsby_core.channel import RemoteError
from rigsby_core.connection import OperatorError
from rigsby_server.runs import PHONE_ORIGIN

MAX_CHARS = 2_000

log = logging.getLogger("rigsby.server")


class PhoneVoice:
    def __init__(self, phone, runs):
        self.phone = phone
        self.runs = runs
        runs.on_finished = self._finished

    def from_phone(self) -> None:
        try:
            reply = self.phone.call("/voice/outbox", {}) or {}
        except OperatorError as e:
            log.info("Voice command from the phone not fetched: %s", e)
            return
        text = " ".join(str(reply.get("text") or "").split())
        if not text:
            self._tell("/voice/started", {"error": "Didn't catch anything."})
            return
        if len(text) > MAX_CHARS:
            self._tell("/voice/started", {"error": "That was too long for one command."})
            return
        try:
            started = self.runs.start({"objective": text, "spoken": True, "source": "phone"}, PHONE_ORIGIN)
        except RemoteError as e:
            self._tell("/voice/started", {"error": e.message})
            return
        self._tell("/voice/started", {"run_id": started["run_id"], "text": text})

    def _finished(self, run) -> None:
        if run.origin != PHONE_ORIGIN or run.task is None:
            return
        self._tell("/voice/finished", {"run_id": run.run_id, "status": run.task.status.value,
                                       "summary": run.task.summary or ""})

    def _tell(self, path: str, payload: dict[str, Any]) -> None:
        try:
            self.phone.call(path, payload, timeout=30)
        except OperatorError:
            pass
