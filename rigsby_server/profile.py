"""The profile this server serves: the email addresses allowed to sign devices in.

One profile per server. Any of these emails can sign in a laptop or the phone with an emailed code
(core/rigsby_core/enroll.py). Stored in config_dir()/server/profile.json.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from rigsby_core import config
from rigsby_core.enroll import normalize_email


def profile_path() -> Path:
    return config.config_dir() / "server" / "profile.json"


def emails() -> list[str]:
    path = profile_path()
    if not path.exists():
        return []
    try:
        return [str(e) for e in json.loads(path.read_text()).get("emails", [])]
    except (ValueError, TypeError, AttributeError):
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
