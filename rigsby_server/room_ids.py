"""Which room IDs are taken on this server, so a room ID is unique across every profile and device.

The server keeps nothing else about rooms (rooms.py). This file holds only a hash of each room's ID,
SHA-256("rigsby room id v1\\n" + ID), never the ID, its passkey or anything in the room, plus when a
temporary room ends (its ID is free again after that). Room IDs are short, so whoever runs the server
could guess which IDs exist by hashing likely names; nothing more.

    config_dir()/server/room_ids.json   {"ids": {"<hash>": <expires_at, 0 = permanent>}}

Laptops claim an ID when creating a room (refused if taken), and report the IDs of the rooms they are
in when they connect, which records rooms created before this list existed.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

from rigsby_core import config

ID_HASH = re.compile(r"^[0-9a-f]{64}$")
_lock = threading.Lock()


def path() -> Path:
    return config.config_dir() / "server" / "room_ids.json"


def _load() -> dict[str, float]:
    try:
        data = json.loads(path().read_text())
        ids = data.get("ids") if isinstance(data, dict) else None
        return {str(k): float(v or 0) for k, v in ids.items()} if isinstance(ids, dict) else {}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _save(ids: dict[str, float]) -> None:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"ids": ids}, f, indent=1, sort_keys=True)
    os.replace(tmp, p)


def _live(ends: float, now: float) -> bool:
    return not ends or ends > now


def taken(id_hash: str) -> bool:
    ends = _load().get(id_hash)
    return ends is not None and _live(ends, time.time())


def claim(id_hash: str, expires_at: float = 0) -> bool:
    """Takes the ID for a new room; False if a room (not ended) already has it."""
    with _lock:
        ids, now = _load(), time.time()
        if id_hash in ids and _live(ids[id_hash], now):
            return False
        ids[id_hash] = float(expires_at or 0)
        _save(ids)
        return True


def record(entries: dict[str, float]) -> None:
    """IDs of rooms laptops are in: kept (a room that exists keeps its ID), the latest end time wins."""
    with _lock:
        ids, changed = _load(), False
        for id_hash, ends in entries.items():
            ends = float(ends or 0)
            old = ids.get(id_hash)
            new = ends if old is None else (0.0 if not old or not ends else max(old, ends))
            if old != new:
                ids[id_hash], changed = new, True
        if changed:
            _save(ids)


def forget_ended() -> int:
    """Drops ended temporary rooms' IDs; returns how many."""
    with _lock:
        ids, now = _load(), time.time()
        keep = {k: v for k, v in ids.items() if _live(v, now)}
        if len(keep) != len(ids):
            _save(keep)
        return len(ids) - len(keep)
