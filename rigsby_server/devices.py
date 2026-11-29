"""Devices signed in to this server, by profile (their email): one phone and any number of laptops each.

Each device's key comes from signing in with an emailed code (enrollment.py); devices paired with the
older pairing codes keep working. Stored in config_dir()/server/devices.json with mode 0600 (it holds
the keys).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from rigsby_core import config
from rigsby_core import crypto

ROLES = ("phone", "laptop")


@dataclass
class Device:
    role: str
    key_id: str
    key_b64: str
    name: str
    paired_at: float
    email: str = ""

    @property
    def key(self) -> bytes:
        return crypto.unb64(self.key_b64)


def devices_path() -> Path:
    return config.config_dir() / "server" / "devices.json"


def load() -> list[Device]:
    path = devices_path()
    if not path.exists():
        return []
    try:
        return [Device(**d) for d in json.loads(path.read_text())]
    except (ValueError, TypeError):
        return []


def _save(devices: list[Device]) -> Path:
    path = devices_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump([asdict(d) for d in devices], f, indent=2)
    os.chmod(path, 0o600)
    return path


def find(role: str, key_id: str) -> Device | None:
    return next((d for d in load() if d.role == role and d.key_id == key_id), None)


def phone(email: str = "") -> Device | None:
    """The phone of the profile `email` ("" is the legacy profile: devices from before profiles)."""
    return next((d for d in load() if d.role == "phone" and d.email == email), None)


def add(role: str, key: bytes, name: str, email: str = "") -> Device:
    """Adds a device. A profile's new phone replaces its old one; laptops accumulate."""
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    device = Device(role, crypto.key_id(key), crypto.b64(key), name, time.time(), email)
    keep = [d for d in load() if d.key_id != device.key_id
            and not (role == "phone" and d.role == "phone" and d.email == email)]
    _save(keep + [device])
    return device


def remove(key_id: str) -> Device | None:
    devices = load()
    gone = next((d for d in devices if d.key_id == key_id), None)
    if gone is not None:
        _save([d for d in devices if d.key_id != key_id])
    return gone
