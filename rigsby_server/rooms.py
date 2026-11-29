"""Rooms between profiles (client/rigsby_client/rooms.py has the whole design).

The server stores nothing about rooms. While a laptop is connected it tells the server which rooms its
profile is in, as tokens (HMAC of the room ID, keyed by the passkey), and the server keeps that in
memory only, forgetting it when the laptop disconnects. Profiles reach each other only through a room:
a request about a room is refused unless the asking laptop presented that room's token, and it reaches
only the laptops (of any profile) that presented the same token. Nobody else can see or reach a room.

    laptop -> server   rooms.announce {tokens, ids?} -> {rooms}          the rooms this laptop is in now
                       rooms.check {token}           -> {members_online} other profiles online in that room
                       rooms.claim {id, expires_at}  -> {ok} | "taken"   a new room's ID (room_ids.py: hashes only)
                       room.sync {token}             -> {transfers, conflicts, devices}
    server -> laptop   room.state | room.bundle | room.apply {token, ...}   (like sync.state/bundle/apply)
                       rooms.list, rooms.act {action, ...}                  (for the phone's room screen)
    phone  -> server   {"type":"event","name":"rooms"}        -> /rooms/state {current, previous} | {error}
                       {"type":"event","name":"room_action"}  -> /rooms/outbox, then /rooms/result {ok, message}
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Any

from rigsby_core.channel import ChannelClosed, RemoteError
from rigsby_core.connection import OperatorError
from rigsby_server import room_ids
from rigsby_server.sync import MemorySync

log = logging.getLogger("rigsby.server")

TOKEN = re.compile(r"^[0-9a-f]{64}$")
MAX_TOKENS = 100
TIMEOUT_S = 60.0
ROOM_METHODS = {"sync.state": "room.state", "sync.bundle": "room.bundle", "sync.apply": "room.apply"}


def _token(value: Any) -> str:
    value = str(value or "").strip().lower()
    if not TOKEN.match(value):
        raise RemoteError("invalid", "That isn't a room token")
    return value


class RoomSync(MemorySync):
    """MemorySync for one room, across the laptops of every profile in it (none of it is kept here)."""

    def __init__(self, registry: "RoomRegistry", room_token: str, activity=None):
        super().__init__(laptops=None, activity=activity, seed_legacy=False)
        self.registry = registry
        self.token = room_token

    def _devices(self) -> list[str]:
        return self.registry.devices(self.token)

    def _request(self, device: str, method: str, params: dict[str, Any] | None = None) -> Any:
        hub, key_id = self.registry.resolve(device)
        if hub is None or not self.registry.holds(hub.email, key_id, self.token):
            raise ChannelClosed("that laptop is no longer in the room")
        return hub.laptops.request(key_id, ROOM_METHODS[method], {**(params or {}), "token": self.token},
                                   timeout=TIMEOUT_S)


class RoomRegistry:
    def __init__(self, profiles, activity=None):
        self.profiles = profiles
        self.activity = activity
        self._lock = threading.Lock()
        self._tokens: dict[tuple[str, str], set[str]] = {}   # (profile email, laptop key id) -> room tokens
        self._syncs: dict[str, RoomSync] = {}

    # --- what the laptops said ----------------------------------------------------------------------

    def announce(self, hub, key_id: str, params: dict[str, Any]) -> dict[str, Any]:
        tokens = params.get("tokens") or []
        if not isinstance(tokens, list) or len(tokens) > MAX_TOKENS:
            raise RemoteError("invalid", "Too many rooms")
        clean = {_token(t) for t in tokens}
        ids = params.get("ids") or []
        if isinstance(ids, list) and len(ids) <= MAX_TOKENS:
            entries = {}
            for entry in ids:
                if isinstance(entry, dict) and room_ids.ID_HASH.match(str(entry.get("id") or "")):
                    try:
                        entries[str(entry["id"])] = float(entry.get("expires_at") or 0)
                    except (TypeError, ValueError):
                        continue
            if entries:
                room_ids.record(entries)
        with self._lock:
            before = self._tokens.get((hub.email, key_id), set())
            if clean:
                self._tokens[(hub.email, key_id)] = clean
            else:
                self._tokens.pop((hub.email, key_id), None)
        for room_token in clean - before:   # newly here: bring this laptop up to date
            threading.Thread(target=self.sync, args=(hub, key_id, {"token": room_token}), daemon=True,
                             name="rigsby-room-sync").start()
        return {"rooms": len(clean)}

    def gone(self, hub, key_id: str) -> None:
        if not hub.laptops._of(key_id):
            with self._lock:
                self._tokens.pop((hub.email, key_id), None)

    def holds(self, email: str, key_id: str, room_token: str) -> bool:
        with self._lock:
            return room_token in self._tokens.get((email, key_id), set())

    def devices(self, room_token: str) -> list[str]:
        """Every connected laptop, of any profile, in that room ("email\\x00key id")."""
        with self._lock:
            pairs = [pair for pair, tokens in self._tokens.items() if room_token in tokens]
        out = []
        for email, key_id in pairs:
            hub = self.profiles.get(email)
            if key_id in hub.laptops.connected():
                out.append(f"{email}\x00{key_id}")
        return sorted(out)

    def resolve(self, device: str):
        email, _, key_id = device.partition("\x00")
        return self.profiles.get(email), key_id

    # --- requests -----------------------------------------------------------------------------------

    def check(self, hub, key_id: str, params: dict[str, Any]) -> dict[str, Any]:
        """How many other profiles are online in the room with this token (0: no such room, a wrong
        passkey, or nobody online). Says nothing else about them."""
        room_token = _token(params.get("token"))
        others = {d.partition("\x00")[0] for d in self.devices(room_token)} - {hub.email}
        return {"members_online": len(others)}

    def claim(self, hub, key_id: str, params: dict[str, Any]) -> dict[str, Any]:
        """A new room's ID, as a hash: refused if any room on this server (of any profile) has it."""
        id_hash = str(params.get("id") or "").strip().lower()
        if not room_ids.ID_HASH.match(id_hash):
            raise RemoteError("invalid", "That isn't a room ID hash")
        try:
            expires_at = float(params.get("expires_at") or 0)
        except (TypeError, ValueError):
            raise RemoteError("invalid", "expires_at must be a time") from None
        if not room_ids.claim(id_hash, expires_at):
            raise RemoteError("taken", "A room with that ID already exists on this server")
        return {"ok": True}

    def sync(self, hub, key_id: str, params: dict[str, Any]) -> dict[str, Any]:
        room_token = _token(params.get("token"))
        if not self.holds(hub.email, key_id, room_token):
            raise RemoteError("not_in_room", "This laptop isn't in that room (announce it first)")
        with self._lock:
            syncer = self._syncs.get(room_token)
            if syncer is None:
                syncer = self._syncs[room_token] = RoomSync(self, room_token)
        result = syncer.announce(key_id)
        if self.activity is not None and result.get("transfers"):
            self.activity.room_synced()
        return result

    # --- the phone's room screen, through one of its profile's laptops -----------------------------

    def _laptop_ask(self, hub, method: str, params: dict[str, Any], timeout: float = 120.0) -> Any:
        last: Exception | None = None
        for key_id in hub.laptops.connected():
            try:
                return hub.laptops.request(key_id, method, params, timeout=timeout)
            except (RemoteError, ChannelClosed, TimeoutError) as e:
                last = e
        raise RemoteError("no_laptop", "Rooms need one of your laptops online with Rigsby running (rigsby start)"
                          + (f" ({last})" if last is not None and not isinstance(last, RemoteError) else ""))

    def to_phone(self, hub) -> None:
        try:
            state = self._laptop_ask(hub, "rooms.list", {}, timeout=60)
        except RemoteError as e:
            state = {"current": [], "previous": [], "error": e.message}
        except Exception as e:  # noqa: BLE001 - never leave the phone waiting
            log.exception("Listing rooms for the phone failed")
            state = {"current": [], "previous": [], "error": f"The server couldn't list rooms ({type(e).__name__})"}
        self._tell_phone(hub, "/rooms/state", state)

    def from_phone(self, hub) -> None:
        try:
            action = hub.phone.call("/rooms/outbox", {}) or {}
        except OperatorError as e:
            log.info("Room action from the phone not fetched: %s", e)
            return
        if not action.get("action"):
            return
        try:
            result = self._laptop_ask(hub, "rooms.act", action)
        except RemoteError as e:
            result = {"ok": False, "message": e.message}
        except Exception as e:  # noqa: BLE001
            log.exception("A room action for the phone failed")
            result = {"ok": False, "message": f"The server couldn't do that ({type(e).__name__})"}
        self._tell_phone(hub, "/rooms/result", result if isinstance(result, dict) else {"ok": False, "message": "?"})
        self.to_phone(hub)

    @staticmethod
    def _tell_phone(hub, path: str, payload: dict[str, Any]) -> None:
        try:
            hub.phone.call(path, payload, timeout=30)
        except OperatorError:
            pass
