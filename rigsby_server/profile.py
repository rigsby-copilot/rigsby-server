"""The allowlist: the emails that may sign devices in, each its own Rigsby profile (profiles.py).

Any of these emails can sign in a laptop or a phone with an emailed code (core/rigsby_core/enroll.py),
and the devices it signs in form that email's profile. No profile is special: each brings its own
Slack, GitHub and Atlas keys on its laptops. Stored in config_dir()/server/profile.json: {"emails": [...]}.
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


def allowed(email: str) -> bool:
    return email in emails()


def _save(values: list[str]) -> None:
    path = profile_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"emails": values}, f, indent=2)


def add(email: str) -> str:
    email = normalize_email(email)
    current = emails()
    if email not in current:
        _save(current + [email])
    return email


def remove(email: str) -> bool:
    email = normalize_email(email)
    current = emails()
    if email not in current:
        return False
    _save([e for e in current if e != email])
    return True
