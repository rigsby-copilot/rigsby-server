"""The phone's WebSocket, as a `Connection` the orchestrator's `Phone` can use.

The phone dials out to the server and stays connected. Each command is today's sealed envelope
(client.connection.seal_command) plus the path and an id, sent as a text frame:

    server -> phone   {"id", "path", "v", "ts", "nonce", "ct"}
    phone -> server   {"id", "v", "nonce", "ct"}                (sealed JSON response)
                      {"id", "error": {"code", "message"}}      (rejected before authentication)
                      binary: u16 id_len || id || nonce || ct  (sealed binary response, e.g. a screenshot)
                      {"type": "event", "name"}                 (a nudge with no content, e.g. "clipboard":
                                                                 the server then asks for it with a command)

Replies are matched to requests by id, each with its own timeout. With no phone connected, a
command fails at once instead of waiting.
"""

from __future__ import annotations

import json
import struct
import threading
import time
from typing import Any, Callable

from rigsby_core.connection import (OperatorError, OperatorUnreachable, open_binary_reply, open_json_reply, seal_command)
from rigsby_core.handshake import CLOSE_REPLACED

DEFAULT_TIMEOUT = 20.0


class PhoneLink:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ws = None
        self._key: bytes | None = None
        self._info: dict[str, Any] = {}
        self._connected_at = 0.0
        self._pending: dict[str, tuple[threading.Event, list]] = {}
        self.changed = threading.Condition()  # notified on connect and disconnect
        self.on_event: Callable[[str], None] | None = None  # the phone's nudges (clipboard.py)

    # --- connection lifecycle (called by the server) ----------------------------------------------

    def serve(self, ws, key: bytes, hello: dict[str, Any]) -> None:
        """Owns `ws` until it closes: replaces any older phone connection, then reads replies."""
        with self._lock:
            old = self._ws
            self._ws, self._key = ws, key
            self._info = {"version": hello.get("version", ""), "key_id": hello.get("key_id", "")}
            self._connected_at = time.time()
        if old is not None:
            self._fail_pending("the phone reconnected")
            try:
                old.close(CLOSE_REPLACED, "replaced by a newer connection")
            except Exception:  # noqa: BLE001
                pass
        self._notify()
        try:
            for frame in ws:
                self._deliver(frame)
        except Exception:  # noqa: BLE001 - closed or reset
            pass
        finally:
            with self._lock:
                current = self._ws is ws
                if current:
                    self._ws = None
            if current:
                self._fail_pending("the phone disconnected")
                self._notify()

    def _deliver(self, frame: str | bytes) -> None:
        if isinstance(frame, bytes):
            if len(frame) < 2:
                return
            (id_len,) = struct.unpack(">H", frame[:2])
            request_id = frame[2:2 + id_len].decode("utf-8", "replace")
            reply = ("binary", frame[2 + id_len:])
        else:
            try:
                env = json.loads(frame)
                request_id = str(env.get("id", ""))
            except (ValueError, AttributeError):
                return
            if env.get("type") == "event" and not request_id:
                # Only an authenticated phone reaches this loop. Handled off the reader thread, since the
                # handler sends commands whose replies this thread must read.
                if self.on_event is not None:
                    threading.Thread(target=self.on_event, args=(str(env.get("name", "")),), daemon=True,
                                     name="rigsby-phone-event").start()
                return
            reply = ("json", env)
        with self._lock:
            waiter = self._pending.get(request_id)
        if waiter is not None:
            waiter[1].append(reply)
            waiter[0].set()

    def _fail_pending(self, why: str) -> None:
        with self._lock:
            waiters = list(self._pending.values())
        for done, box in waiters:
            box.append(("gone", why))
            done.set()

    def _notify(self) -> None:
        with self.changed:
            self.changed.notify_all()

    def close(self) -> None:
        with self._lock:
            ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass

    # --- Connection ---------------------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._ws is not None

    def health(self) -> dict[str, Any]:
        with self._lock:
            if self._ws is None:
                return {"connected": False}
            return {"connected": True, **self._info, "connected_for_s": round(time.time() - self._connected_at)}

    def call(self, path: str, payload: dict[str, Any] | None = None, *, binary: bool = False,
             retries: int = 0, timeout: float | None = None) -> Any:
        for attempt in range(retries + 1):
            try:
                return self._call_once(path, payload or {}, binary=binary, timeout=timeout or DEFAULT_TIMEOUT)
            except OperatorUnreachable:
                if attempt == retries:
                    raise
                time.sleep(0.5 * (attempt + 1))
        raise AssertionError("unreachable")

    def _call_once(self, path: str, payload: dict[str, Any], *, binary: bool, timeout: float) -> Any:
        with self._lock:
            ws, key = self._ws, self._key
        if ws is None or key is None:
            raise OperatorUnreachable("The phone is not connected to the Rigsby server (is the operator running?)")
        command = seal_command(key, path, payload)
        done, box = threading.Event(), []
        with self._lock:
            self._pending[command.request_id] = (done, box)
        try:
            try:
                ws.send(json.dumps({"id": command.request_id, "path": path, **command.envelope}))
            except Exception as e:  # noqa: BLE001
                raise OperatorUnreachable(f"Could not send {path} to the phone: {e}") from e
            if not done.wait(timeout):
                raise OperatorUnreachable(f"The phone did not answer {path} within {timeout:g}s")
        finally:
            with self._lock:
                self._pending.pop(command.request_id, None)
        kind, body = box[0]
        if kind == "gone":
            raise OperatorUnreachable(f"{path}: {body}")
        if kind == "binary":
            if not binary:
                raise OperatorError(f"Unexpected binary response from {path}")
            return open_binary_reply(key, command, body, path)
        return open_json_reply(key, command, body, path)
