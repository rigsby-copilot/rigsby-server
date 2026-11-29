#!/usr/bin/env python3
"""Install `rigsby-server` from this checkout: on your PATH, optionally as a systemd service.

    python3 install.py        the `rigsby-server` command; on Linux, optionally a systemd service, and
                              the public activity page nginx serves (/var/www/rigsby)

The command is an editable uv tool install of this checkout, so `git pull` updates it; restart the
service to load new code. Standard library only.
"""

from __future__ import annotations

import argparse
import getpass
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parent
SERVICE_TEMPLATE = ROOT / "deploy" / "rigsby-server.service"
SERVICE_PATH = Path("/etc/systemd/system/rigsby-server.service")
ACTIVITY_PAGE = ROOT / "deploy" / "activity" / "index.html"
ACTIVITY_DIR = Path("/var/www/rigsby")  # where nginx serves the public activity page (deploy/nginx-rigsby.conf)
ASSUME_YES = False

# --- small helpers ---------------------------------------------------------------------------------


def say(text: str = "") -> None:
    print(text, flush=True)


def step(text: str) -> None:
    say(f"\n==> {text}")


def fail(text: str) -> NoReturn:
    say(f"\nError: {text}")
    raise SystemExit(1)


def ask(question: str, default: bool = True) -> bool:
    if ASSUME_YES:
        return default
    hint = "[Y/n]" if default else "[y/N]"
    while True:
        answer = input(f"{question} {hint} ").strip().lower()
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False


def choose(question: str, options: list[tuple[str, str]]) -> str:
    say(question)
    for i, (_, label) in enumerate(options, 1):
        say(f"  {i}) {label}")
    while True:
        answer = input(f"Choose 1-{len(options)}: ").strip()
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1][0]
        for key, _ in options:
            if answer.lower() == key:
                return key


def run(cmd: list[str], *, cwd: Path | None = None, check: bool = True, env: dict | None = None,
        quiet: bool = False) -> int:
    say("   $ " + " ".join(cmd))
    sink = subprocess.DEVNULL if quiet else None
    code = subprocess.call(cmd, cwd=cwd, env=env, stdout=sink, stderr=sink)
    if check and code != 0:
        fail(f"`{' '.join(cmd)}` failed (exit {code}).")
    return code


def output(cmd: list[str], **kwargs) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, **kwargs).stdout


# --- uv ---------------------------------------------------------------------------------------------


def find_uv() -> str:
    found = shutil.which("uv") or next((str(p) for p in (Path.home() / ".local/bin/uv", Path.home() / ".cargo/bin/uv")
                                        if p.exists()), None)
    if found:
        return found
    step("uv (the Python package manager Rigsby uses) is not installed")
    if not ask("Install uv now from astral.sh?"):
        fail("uv is required: https://docs.astral.sh/uv/getting-started/installation/")
    run(["sh", "-c", "curl -LsSf https://astral.sh/uv/install.sh | sh"])
    found = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
    if not Path(found).exists():
        fail("uv was installed but cannot be found; open a new terminal and run this again.")
    return found


def install_tool(uv: str, package_dir: str, command: str) -> Path:
    """`uv tool install --editable` the package; returns the command's path."""
    run([uv, "tool", "install", "--force", "--editable", package_dir], cwd=ROOT)
    bin_dir = Path(output([uv, "tool", "dir", "--bin"]).strip() or Path.home() / ".local/bin")
    path = bin_dir / command
    if not path.exists():
        fail(f"{command} was not installed at {path}.")
    on_path = str(bin_dir) in os.environ.get("PATH", "").split(os.pathsep)
    if not on_path:
        step(f"Adding {bin_dir} to your PATH")
        run([uv, "tool", "update-shell"], check=False)
        say(f"   Open a new terminal (or run: export PATH=\"{bin_dir}:$PATH\") to use `{command}`.")
    return path


# --- server -------------------------------------------------------------------------------------


def install_server() -> None:
    uv = find_uv()
    step("Installing the `rigsby-server` command")
    path = install_tool(uv, ".", "rigsby-server")
    if shutil.which("claude") is None and not (Path.home() / ".local/bin/claude").exists():
        say("\n   Note: the `claude` CLI is not installed. The agent needs it: "
            "curl -fsSL https://claude.ai/install.sh | bash, then run `claude` once to sign in.")
    install_activity_page()
    if platform.system() == "Linux" and shutil.which("systemctl"):
        if ask("Run the server as a systemd service (starts at boot, restarts on failure; uses sudo)?"):
            install_service(path)
            return
    say(f"""
Done: `rigsby-server` is installed ({path}).

Next:
  rigsby-server profile add you@example.com   # who may sign devices in (codes are emailed)
  rigsby-server serve                 # listens on 127.0.0.1:8770 (put nginx in front: deploy/README.md)""")


def install_activity_page() -> None:
    """Copies deploy/activity/index.html to where nginx serves it, when this machine runs nginx."""
    if platform.system() != "Linux" or not (ACTIVITY_DIR.exists() or shutil.which("nginx")):
        return
    target = ACTIVITY_DIR / "index.html"
    try:
        if target.read_bytes() == ACTIVITY_PAGE.read_bytes():
            say(f"\n   The activity page at {target} is up to date.")
            return
    except OSError:
        pass
    if not ACTIVITY_DIR.exists() and not ask(f"Install the public activity page in {ACTIVITY_DIR} for nginx?"):
        return
    step(f"Installing the activity page ({target})")
    run(["sudo", "install", "-d", "-m", "755", str(ACTIVITY_DIR)])
    run(["sudo", "install", "-m", "644", str(ACTIVITY_PAGE), str(target)])


def render_service(binary: Path) -> str:
    user = getpass.getuser()
    group = output(["id", "-gn"]).strip() or user
    text = SERVICE_TEMPLATE.read_text()
    for key, value in {"@USER@": user, "@GROUP@": group, "@HOME@": str(Path.home()),
                       "@RIGSBY_SERVER@": str(binary), "@PATH_DIR@": str(binary.parent)}.items():
        text = text.replace(key, value)
    leftover = re.findall(r"@[A-Z_]+@", text)
    if leftover:
        fail(f"Unfilled placeholders in {SERVICE_TEMPLATE}: {leftover}")
    return text


def install_service(binary: Path) -> None:
    step(f"Installing {SERVICE_PATH}")
    with tempfile.NamedTemporaryFile("w", suffix=".service", delete=False) as f:
        f.write(render_service(binary))
        tmp = f.name
    try:
        run(["sudo", "install", "-m", "644", tmp, str(SERVICE_PATH)])
    finally:
        os.unlink(tmp)
    run(["sudo", "systemctl", "daemon-reload"])
    run(["sudo", "systemctl", "enable", "rigsby-server"])
    run(["sudo", "systemctl", "restart", "rigsby-server"])
    run(["systemctl", "--no-pager", "--lines=0", "status", "rigsby-server"], check=False)
    say(f"""
Done: rigsby-server runs as a service ({binary}).

  curl http://127.0.0.1:8770/health
  journalctl -u rigsby-server -f       # logs
  rigsby-server profile add you@example.com   # who may sign in; set RESEND_API_KEY in /etc/rigsby/env
For HTTPS (nginx + certbot) and the public activity page, see deploy/README.md.""")


# --- main ---------------------------------------------------------------------------------------


def main() -> None:
    global ASSUME_YES
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-y", "--yes", action="store_true", help="accept the default answer to every question")
    ASSUME_YES = parser.parse_args().yes
    if sys.version_info < (3, 8):
        fail("Python 3.8 or newer is needed to run the installer.")
    install_server()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        say("\nCancelled.")
        raise SystemExit(130)
