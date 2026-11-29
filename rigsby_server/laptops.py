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
    """A laptop may hold several connections at once (its background process plus a short `rigsby status`
    or `rigsby run`); each is a Peer. Requests to a laptop go to its longest-lived connection."""

    MAX_PER_LAPTOP = 8

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._peers: dict[str, list[Peer]] = {}  # key_id -> its connections, oldest first
        self.changed = threading.Condition()

    def attach(self, key_id: str, peer: Peer) -> None:
        with self._lock:
            peers = self._peers.setdefault(key_id, [])
            peers.append(peer)
            extra = peers[: max(0, len(peers) - self.MAX_PER_LAPTOP)]
            del peers[: len(extra)]
        for old in extra:
            try:
                old.ws.close(CLOSE_REPLACED, "replaced by a newer connection")
            except Exception:  # noqa: BLE001
                pass
            old.close()
        with self.changed:
            self.changed.notify_all()

    def detach(self, key_id: str, peer: Peer) -> None:
        with self._lock:
            peers = self._peers.get(key_id, [])
            if peer in peers:
                peers.remove(peer)
            if not peers:
                self._peers.pop(key_id, None)
        with self.changed:
            self.changed.notify_all()

    def _of(self, key_id: str) -> list[Peer]:
        with self._lock:
            return [p for p in self._peers.get(key_id, []) if not p.closed.is_set()]

    def request(self, key_id: str, method: str, params: dict[str, Any] | None = None, timeout: float = 30.0) -> Any:
        """A request to one laptop. Raises ChannelClosed if it is not connected, RemoteError, TimeoutError."""
        for peer in self._of(key_id):
            try:
                return peer.request(method, params or {}, timeout=timeout)
            except ChannelClosed:
                continue  # that connection just ended (a short command): try the laptop's next one
        raise ChannelClosed(f"laptop {key_id} is not connected")

    def notify_one(self, key_id: str, name: str, params: dict[str, Any]) -> bool:
        """An event to one laptop, on its longest-lived connection; False if it isn't connected."""
        for peer in self._of(key_id):
            try:
                peer.notify(name, params)
                return True
            except ChannelClosed:
                continue
        return False

    def connected(self) -> list[str]:
        with self._lock:
            return [k for k, peers in self._peers.items() if peers]

    def broadcast(self, name: str, params: dict[str, Any]) -> None:
        with self._lock:
            peers = [p for ps in self._peers.values() for p in ps]
        for peer in peers:
            try:
                peer.notify(name, params)
            except ChannelClosed:
                pass

    def _peer_for(self, prefer: str | None, prefer_peer: Peer | None = None) -> Peer | None:
        """The connection that started the run, else that laptop's newest, else any laptop's."""
        if prefer_peer is not None and not prefer_peer.closed.is_set():
            return prefer_peer
        if prefer and (mine := self._of(prefer)):
            return mine[-1]
        with self._lock:
            alive = [p for ps in self._peers.values() for p in ps if not p.closed.is_set()]
        return alive[-1] if alive else None

    def ask(self, prefer: str | None, method: str, params: dict[str, Any], timeout: float,
            cancel: threading.Event, prefer_peer: Peer | None = None) -> Any | None:
        """Ask a laptop and wait for the answer; None on timeout, cancel, or no laptop in time."""
        deadline = time.monotonic() + timeout
        while not cancel.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            peer = self._peer_for(prefer, prefer_peer)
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
                 activity=None, origin_peer: Peer | None = None, phone_asker=None):
        # A run started on the phone asks there (phone_voice.PhoneAsker), else on a laptop.
        self.phone_asker = phone_asker
        self.origin_peer = origin_peer  # the connection that started the run gets its questions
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

    def _on_phone(self) -> bool:
        return self.phone_asker is not None and self.phone_asker.available

    def confirm(self, action: str, reasons: list[str], biometric: bool = False) -> bool:
        """biometric: the laptop asks for the user's fingerprint to approve (drawing the unlock pattern);
        a laptop without a reader, or an older one, shows the usual Approve button."""
        device = "phone" if self._on_phone() else "laptop"
        if self.activity is not None:
            self.activity.approval_asked(device)
        if device == "phone":
            answer = self.phone_asker.ask("approval", action, reasons, APPROVAL_TIMEOUT, self.cancel)
        else:
            answer = self.laptops.ask(self.origin, "ui.confirm",
                                      {"run_id": self.run_id, "action": action, "reasons": reasons,
                                       **({"biometric": True} if biometric else {})},
                                      APPROVAL_TIMEOUT, self.cancel, prefer_peer=self.origin_peer)
        approved = bool(answer and answer.get("approved"))
        if self.activity is not None:
            self.activity.approval_answered(approved, device)
        return approved

    def ask(self, question: str) -> str:
        device = "phone" if self._on_phone() else "laptop"
        if self.activity is not None:
            self.activity.question_asked(device)
        if device == "phone":
            answer = self.phone_asker.ask("question", question, [], ANSWER_TIMEOUT, self.cancel)
        else:
            answer = self.laptops.ask(self.origin, "ui.ask", {"run_id": self.run_id, "question": question},
                                      ANSWER_TIMEOUT, self.cancel, prefer_peer=self.origin_peer)
        text = str((answer or {}).get("answer", ""))
        if self.activity is not None:
            self.activity.question_answered(bool(text), device)
        return text
