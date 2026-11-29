"""The allowlist: the emails that may sign devices in, each its own Rigsby profile (profiles.py).

Any of these emails can sign in a laptop or a phone with an emailed code (core/rigsby_core/enroll.py),
and the devices it signs in form that email's profile. No profile is special: each brings its own
Slack, GitHub and Atlas keys on its laptops. Stored in config_dir()/server/profile.json:
{"emails": [...], "allowlist": true}.

The allowlist can be turned off (`rigsby-server allowlist off`): then any email can sign in. Turning it
back on signs out every device whose email isn't on it (app.py, AllowlistGuard); their data stays on
the devices.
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


def enabled() -> bool:
    """Whether only the emails on the list may sign in (the default)."""
    return _load().get("allowlist", True) is not False


def allowed(email: str) -> bool:
    """May this email sign in and use the server? With the allowlist off, any email may."""
    return bool(email) and (not enabled() or email in emails())


def _save(values: list[str], on: bool | None = None) -> None:
    path = profile_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"emails": values, "allowlist": enabled() if on is None else on}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)


def set_enabled(on: bool) -> None:
    _save(emails(), on)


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
