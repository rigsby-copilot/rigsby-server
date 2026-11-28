"""Connected laptops, and the orchestrator's UserInterface implemented over their channels.

Events (what Rigsby is doing) go to every connected laptop. Questions that need an answer
(approve this? which account?) go to the laptop that started the run, or to any laptop if that one
is gone. If the laptop disconnects while a question is open, the question is sent again when a
laptop reconnects, until it is answered, times out (declined) or the run is stopped.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from rigsby_server.agent.planner import Decision, decision_to_json
from rigsby_core.channel import Cancelled, ChannelClosed, Peer, RemoteError
from rigsby_core.handshake import CLOSE_REPLACED
from rigsby_core.models.task import Step

APPROVAL_TIMEOUT = 180.0
ANSWER_TIMEOUT = 300.0


class Laptops:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._peers: dict[str, Peer] = {}  # key_id -> peer
        self.changed = threading.Condition()

    def attach(self, key_id: str, peer: Peer) -> None:
        with self._lock:
            old = self._peers.get(key_id)
            self._peers[key_id] = peer
        if old is not None and old is not peer:
            try:
                old.ws.close(CLOSE_REPLACED, "replaced by a newer connection")
            except Exception:  # noqa: BLE001
                pass
            old.close()
        with self.changed:
            self.changed.notify_all()

    def detach(self, key_id: str, peer: Peer) -> None:
        with self._lock:
            if self._peers.get(key_id) is peer:
                del self._peers[key_id]
        with self.changed:
            self.changed.notify_all()

    def request(self, key_id: str, method: str, params: dict[str, Any] | None = None, timeout: float = 30.0) -> Any:
        """A request to one laptop. Raises ChannelClosed if it is not connected, RemoteError, TimeoutError."""
        with self._lock:
            peer = self._peers.get(key_id)
        if peer is None:
            raise ChannelClosed(f"laptop {key_id} is not connected")
        return peer.request(method, params or {}, timeout=timeout)

    def connected(self) -> list[str]:
        with self._lock:
            return list(self._peers)

    def broadcast(self, name: str, params: dict[str, Any]) -> None:
        with self._lock:
            peers = list(self._peers.values())
        for peer in peers:
            try:
                peer.notify(name, params)
            except ChannelClosed:
                pass

    def _peer_for(self, prefer: str | None) -> Peer | None:
        with self._lock:
            if prefer and prefer in self._peers:
                return self._peers[prefer]
            return next(iter(self._peers.values()), None)

    def ask(self, prefer: str | None, method: str, params: dict[str, Any], timeout: float,
            cancel: threading.Event) -> Any | None:
        """Ask a laptop and wait for the answer; None on timeout, cancel, or no laptop in time."""
        deadline = time.monotonic() + timeout
        while not cancel.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            peer = self._peer_for(prefer)
            if peer is None:
                with self.changed:
                    self.changed.wait(min(1.0, remaining))
                continue
            try:
                return peer.request(method, params, timeout=remaining, cancel=cancel)
            except (TimeoutError, Cancelled, RemoteError):
                return None
            except ChannelClosed:
                continue  # reconnecting: ask again on the next connection
        return None


class RemoteUI:
    """The orchestrator's UserInterface, shown on the laptop(s)."""

    def __init__(self, laptops: Laptops, run_id: str, origin: str | None, cancel: threading.Event,
                 activity=None):
        self.laptops = laptops
        self.activity = activity  # the public, redacted log (activity.py): kinds of events only
        self.run_id = run_id
        self.origin = origin
        self.cancel = cancel

    def info(self, message: str) -> None:
        self.laptops.broadcast("ui.info", {"run_id": self.run_id, "message": message})

    def decision(self, step: Step, decision: Decision) -> None:
        if self.activity is not None:
            self.activity.decision(step.action.type)
        self.laptops.broadcast("ui.decision", {"run_id": self.run_id, "step": step.to_json(),
                                               "decision": decision_to_json(decision)})

    def result(self, step: Step) -> None:
        self.laptops.broadcast("ui.result", {"run_id": self.run_id, "step": step.to_json()})

    def confirm(self, action: str, reasons: list[str]) -> bool:
        if self.activity is not None:
            self.activity.approval_asked()
        answer = self.laptops.ask(self.origin, "ui.confirm",
                                  {"run_id": self.run_id, "action": action, "reasons": reasons},
                                  APPROVAL_TIMEOUT, self.cancel)
        approved = bool(answer and answer.get("approved"))
        if self.activity is not None:
            self.activity.approval_answered(approved)
        return approved

    def ask(self, question: str) -> str:
        if self.activity is not None:
            self.activity.question_asked()
        answer = self.laptops.ask(self.origin, "ui.ask", {"run_id": self.run_id, "question": question},
                                  ANSWER_TIMEOUT, self.cancel)
        text = str((answer or {}).get("answer", ""))
        if self.activity is not None:
            self.activity.question_answered(bool(text))
        return text
