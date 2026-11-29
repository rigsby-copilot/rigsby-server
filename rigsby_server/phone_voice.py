"""Commands from the phone, spoken or typed: the same runs a laptop starts with push-to-talk.

The phone transcribes on the device and keeps the text; like the shared clipboard, it nudges the
server, which fetches the text with a sealed command and starts a run (runs.py). The run is shown on
the laptops as usual, and the phone hears how it ended.

    phone  -> server   {"type": "event", "name": "voice"}
    server -> phone    /voice/outbox                     -> {text, spoken}   (spoken false: typed)
                       /voice/started {run_id} | {error}
                       /voice/finished {run_id, status, summary}

A run started on the phone asks its questions and approvals on the phone, where the user is
(`PhoneAsker`); a laptop gets them only when the phone is offline. The phone handles commands one at a
time, so it can't hold a command open while the user thinks: it shows the question as a notification
and sends the answer back with a nudge, which the server collects with a sealed command.

    server -> phone    /ui/ask {id, kind: "question" | "approval", text, reasons?}   (returns at once)
    phone  -> server   {"type": "event", "name": "answer"}
    server -> phone    /ui/answer -> {id, answer?, approved?}
                       /ui/ask_done {id}                     (answered elsewhere, timed out or stopped)
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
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
            # Typed text is exact; spoken text may have been misheard (the agent allows for that).
            spoken = reply.get("spoken") is not False   # older apps only speak
            started = self.runs.start({"objective": text, "spoken": spoken, "source": "phone"}, PHONE_ORIGIN)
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


class PhoneAsker:
    """Asks the user on the phone and waits for the answer (see the module docstring)."""

    def __init__(self, phone, activity=None):
        self.phone = phone
        self.activity = activity
        self._lock = threading.Lock()
        self._waiting: dict[str, tuple[threading.Event, list]] = {}

    @property
    def available(self) -> bool:
        return self.phone.connected

    def ask(self, kind: str, text: str, reasons: list[str], timeout: float, cancel: threading.Event) -> dict | None:
        """The phone's answer ({answer} or {approved}); None on timeout, stop, or if the phone can't be asked."""
        ask_id = uuid.uuid4().hex[:10]
        done, box = threading.Event(), []
        with self._lock:
            self._waiting[ask_id] = (done, box)
        try:
            try:
                self.phone.call("/ui/ask", {"id": ask_id, "kind": kind, "text": text, "reasons": reasons}, timeout=20)
            except OperatorError as e:
                log.info("Couldn't ask on the phone: %s", e)
                return None
            deadline = time.monotonic() + timeout
            while not done.wait(0.25):
                if cancel.is_set() or time.monotonic() >= deadline:
                    break
            return box[0] if box else None
        finally:
            with self._lock:
                self._waiting.pop(ask_id, None)
            if not box:  # take the question off the phone
                threading.Thread(target=self._done, args=(ask_id,), daemon=True, name="rigsby-ask-done").start()

    def answered(self) -> None:
        """The phone nudged "answer": collect it and hand it to whoever is waiting."""
        try:
            reply = self.phone.call("/ui/answer", {}) or {}
        except OperatorError as e:
            log.info("Answer from the phone not fetched: %s", e)
            return
        with self._lock:
            waiter = self._waiting.get(str(reply.get("id") or ""))
        if waiter is not None:
            waiter[1].append(reply)
            waiter[0].set()

    def _done(self, ask_id: str) -> None:
        try:
            self.phone.call("/ui/ask_done", {"id": ask_id})
        except OperatorError:
            pass
