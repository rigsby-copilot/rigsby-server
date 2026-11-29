"""Rigsby's memory, as the agent sees it during a run. The server keeps no copy.

The memory lives in a git repository on each of the user's devices (rigsby_client/memory_repo.py) and
is kept in step by sync.py. For a run, `DeviceMemory` reads it from the device that started the run
(or any online device) and sends `remember` notes back to that device, which commits them; the
server then shares the commit with the other devices.
"""

from __future__ import annotations

import logging
import threading

from rigsby_core import notes
from rigsby_core.channel import ChannelClosed, RemoteError

log = logging.getLogger("rigsby.server")


class MemoryUnavailable(Exception):
    pass


class NoMemory:
    """No device to hold the memory (or in tests)."""

    def for_prompt(self) -> str:
        return ""

    def add(self, note: str) -> str:
        raise MemoryUnavailable("no device is online to keep the note")

    rooms = ""

    def room_message(self, room: str, to: str | None, text: str, kind: str = "message") -> dict:
        raise MemoryUnavailable("no laptop is online to send it")


class DeviceMemory:
    def __init__(self, laptops, origin: str | None, sync=None):
        self.laptops = laptops
        self.origin = origin
        self.sync = sync
        self._last = ""
        self._rooms = ""

    def _devices(self) -> list[str]:
        online = self.laptops.connected()
        return ([self.origin] if self.origin in online else []) + [k for k in online if k != self.origin]

    def for_prompt(self) -> str:
        """Read fresh for every decision, so edits apply mid-run; the last copy if no device answers."""
        for key_id in self._devices():
            try:
                reply = self.laptops.request(key_id, "memory.read", timeout=10) or {}
                self._last = str(reply.get("text", ""))
                self._rooms = str(reply.get("rooms") or "")
                break
            except (ChannelClosed, RemoteError, TimeoutError) as e:
                log.info("Memory read from %s failed: %s", key_id, e)
        text = notes.for_prompt(self._last)
        rooms = self._rooms
        if rooms:
            # The rooms this profile is in (rooms with other people's Rigsbys): who is in each, what each is
            # responsible for, and the room's shared collaboration.md.
            text = (text + "\n\n" if text else "") + "Rooms you are in with other people:\n" + rooms
        return text

    @property
    def rooms(self) -> str:
        """The rooms context from the last read ("" when the profile is in no room)."""
        return self._rooms

    def room_message(self, room: str, to: str | None, text: str, kind: str = "message") -> dict:
        """A message (or a request, for one member's Rigsby) to a room, sent by one of the user's laptops."""
        for key_id in self._devices():
            try:
                return self.laptops.request(key_id, "rooms.message",
                                            {"room": room, "to": to, "text": text, "kind": kind}, timeout=30) or {}
            except RemoteError as e:
                if e.kind == "room":       # the laptop said why (no such member, not in the room, …)
                    raise ValueError(e.message) from e
                log.info("Room message through %s failed: %s", key_id, e)
            except (ChannelClosed, TimeoutError) as e:
                log.info("Room message through %s failed: %s", key_id, e)
        raise MemoryUnavailable("none of your laptops with Rigsby running (rigsby start) is online to send it")

    def add(self, note: str) -> str:
        note = notes.clean_note(note)
        for key_id in self._devices():
            try:
                self.laptops.request(key_id, "memory.append", {"note": note}, timeout=20)
            except (ChannelClosed, RemoteError, TimeoutError) as e:
                log.info("Memory note to %s failed: %s", key_id, e)
                continue
            if self.sync is not None:
                threading.Thread(target=self.sync.announce, args=(key_id,), daemon=True,
                                 name="rigsby-memory-sync").start()
            return note
        raise MemoryUnavailable("no device is online to keep the note")
