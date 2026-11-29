"""The allowlist: the emails that may sign devices in, each its own Rigsby profile (profiles.py).

Any of these emails can sign in a laptop or a phone with an emailed code (core/rigsby_core/enroll.py),
and the devices it signs in form that email's profile. Owners are the server operator's own profiles:
only their runs may use the server's connectors (Slack, GitHub, Atlas). Every email added before
owners existed is an owner. Stored in config_dir()/server/profile.json: {"emails": [...], "owners": [...]}.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from rigsby_core import config
from rigsby_core.enroll import normalize_email


def profile_path() -> Path:
    return config.config_dir() / "server" / "profile.json"


def _load() -> dict:
    path = profile_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def emails() -> list[str]:
    try:
        return [str(e) for e in _load().get("emails", [])]
    except TypeError:
        return []


def owners() -> list[str]:
    data = _load()
    if "owners" not in data:   # from before owners existed: everyone on the list was the one profile
        return emails()
    try:
        return [str(e) for e in data.get("owners") or [] if str(e) in emails()]
    except TypeError:
        return []


def is_owner(email: str) -> bool:
    return email in owners()


def allowed(email: str) -> bool:
    return email in emails()


def _save(values: list[str], owner_values: list[str] | None = None) -> None:
    path = profile_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"emails": values, "owners": [e for e in (owners() if owner_values is None else owner_values)
                                                 if e in values]}, f, indent=2)


def add(email: str, owner: bool = False) -> str:
    email = normalize_email(email)
    current, owning = emails(), owners()
    if email not in current:
        current = current + [email]
    if owner and email not in owning:
        owning = owning + [email]
    _save(current, owning)
    return email


def remove(email: str) -> bool:
    email = normalize_email(email)
    current = emails()
    if email not in current:
        return False
    _save([e for e in current if e != email], [e for e in owners() if e != email])
    return True
