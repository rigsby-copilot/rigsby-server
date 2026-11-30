"""`rigsby-server update`: updates this server with uv.

Installed from PyPI (`uv tool install rigsby-server`): `uv tool upgrade`. Installed from a git checkout
(install.py): pulls it, fast-forward only, and installs it again with uv. The running server keeps the old
version until it is restarted: --restart does that for the systemd service.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from importlib import metadata
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

PACKAGE = "rigsby-server"
CORE = "rigsby-core"
PYPI = f"https://pypi.org/pypi/{PACKAGE}/json"


class UpdateError(Exception):
    pass


def find_uv() -> str:
    exe = "uv.exe" if os.name == "nt" else "uv"
    for found in (shutil.which("uv"), Path.home() / ".local/bin" / exe, Path.home() / ".cargo/bin" / exe):
        if found and Path(found).exists():
            return str(found)
    raise UpdateError("uv was not found: https://docs.astral.sh/uv/getting-started/installation/")


def versions() -> dict[str, str]:
    """The installed versions, read from disk again (an update replaces them under this process)."""
    importlib.invalidate_caches()
    out = {}
    for name in (PACKAGE, CORE):
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            pass
    return out


def checkout() -> Path | None:
    """The source folder of an install from a checkout; None when installed from PyPI."""
    try:
        origin = json.loads(metadata.distribution(PACKAGE).read_text("direct_url.json") or "{}")
    except (metadata.PackageNotFoundError, ValueError):
        return None
    url = str(origin.get("url") or "")
    return Path(url2pathname(urlsplit(url).path)) if url.startswith("file:") else None


def receipt() -> str | None:
    """uv's record of this tool install; None when uv didn't install it as a tool."""
    path = Path(sys.prefix) / "uv-receipt.toml"
    return path.read_text(encoding="utf-8") if path.is_file() else None


def requirement(text: str) -> str:
    """What to give `uv tool install` to get this install again without a version pin, e.g. rigsby[voice]."""
    entry = re.search(r'\{[^}]*name = "%s"[^}]*\}' % re.escape(PACKAGE), text)
    extras = re.search(r"extras = \[([^\]]*)\]", entry.group(0)) if entry else None
    names = re.findall(r'"([A-Za-z0-9_-]+)"', extras.group(1)) if extras else []
    return PACKAGE + (f"[{','.join(names)}]" if names else "")


def upgrade_command(uv: str) -> list[str]:
    # --reinstall-package also refreshes what uv remembers of PyPI, so a release made minutes ago is seen.
    return [uv, "tool", "upgrade", PACKAGE, "--reinstall-package", PACKAGE, "--reinstall-package", CORE]


def latest() -> str | None:
    """PyPI's latest version; None if it can't be read (the update itself doesn't need it)."""
    try:
        request = urllib.request.Request(PYPI, headers={"User-Agent": PACKAGE})
        with urllib.request.urlopen(request, timeout=10) as res:
            return str(json.load(res)["info"]["version"])
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError):
        return None


def newer(a: str, b: str) -> bool:
    """Whether version a is newer than b (plain x.y.z; anything else never counts as newer)."""
    def key(v: str) -> tuple[int, ...] | None:
        return tuple(int(n) for n in v.split(".")) if re.fullmatch(r"\d+(\.\d+)*", v) else None
    ka, kb = key(a), key(b)
    return ka is not None and kb is not None and ka > kb


def run(cmd: list[str]) -> None:
    print("$ " + " ".join(cmd), flush=True)
    try:
        code = subprocess.call(cmd)
    except OSError as e:
        raise UpdateError(f"Could not run {cmd[0]}: {e}") from e
    if code != 0:
        raise UpdateError(f"`{' '.join(cmd)}` failed (exit {code}).")


def report(before: dict[str, str], after: dict[str, str]) -> bool:
    """Prints what changed; whether anything did."""
    changed = [f"{n} {before.get(n, '?')} -> {v}" for n, v in after.items() if before.get(n) != v]
    print("Updated: " + ", ".join(changed) + "." if changed else f"{PACKAGE} {after.get(PACKAGE, '?')}: nothing newer was installed.")
    return bool(changed)


def explain_pin(text: str, installed: str) -> None:
    available = latest()
    if available and newer(available, installed):
        print(f"{PACKAGE} {available} is on PyPI, but uv kept {installed}: this install is probably pinned to a version. "
              f'To update it: uv tool install --force "{requirement(text)}"')

SERVICE = "rigsby-server"


def cmd_update(args: argparse.Namespace) -> int:
    try:
        return _update(args.restart)
    except UpdateError as e:
        print(e)
        return 1


def _head(folder: Path) -> str:
    done = subprocess.run(["git", "-C", str(folder), "rev-parse", "HEAD"], capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else ""


def _update(restart: bool) -> int:
    folder, text = checkout(), receipt()
    if text is None:
        raise UpdateError("This server wasn't installed with `uv tool install`. Update it the way it was installed, "
                          "e.g. pip install -U rigsby-server")
    uv = find_uv()
    before = versions()
    if folder is not None:
        head = _head(folder) if shutil.which("git") else ""
        if not head:
            raise UpdateError(f"The server is installed from {folder}, which isn't a git checkout git can read.")
        run(["git", "-C", str(folder), "pull", "--ff-only"])
        changed = _head(folder) != head
        if changed:
            print(f"Updated {folder}: {head[:7]} -> {_head(folder)[:7]}")
        run([uv, "tool", "install", "--force", "--editable", str(folder)])
        changed = report(before, versions()) or changed
    else:
        run(upgrade_command(uv))
        after = versions()
        changed = report(before, after)
        if not changed:
            explain_pin(text, after.get(PACKAGE, ""))
    if restart:   # even when nothing changed: an earlier update may not have been restarted into
        run(["sudo", "systemctl", "restart", SERVICE])
        print("Restarted the server.")
    elif changed:
        print("The running server still has the old version. Restarting it ends any run in progress: "
              f"sudo systemctl restart {SERVICE}   (or: rigsby-server update --restart)")
    return 0


def add_parser(sub) -> None:
    p = sub.add_parser("update", help="update this server to the latest version (with uv)")
    p.add_argument("--restart", action="store_true", help="also restart the systemd service (uses sudo)")
    p.set_defaults(func=cmd_update)
