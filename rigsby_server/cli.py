"""`rigsby-server`: run the Rigsby server and manage what is paired with it and set up on it.

    rigsby-server serve                     run the server (phone and laptops connect to it)
    rigsby-server pair phone                pair the phone (enter the code the phone shows)
    rigsby-server pair phone --import F     reuse an existing phone pairing (a laptop's pairing.json)
    rigsby-server pair laptop               show a code to enter with `rigsby connect` on a laptop
    rigsby-server devices | unpair KEY_ID
    rigsby-server slack|github|atlas|memory  connectors and notes (they run here, with the agent)
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import sys
import time
from pathlib import Path

from rigsby_core import crypto
from rigsby_server import devices
from rigsby_server.app import DEFAULT_PORT, RigsbyServer


def cmd_serve(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    phone = devices.phone()
    laptops = [d for d in devices.load() if d.role == "laptop"]
    if phone is None:
        print("No phone paired yet: rigsby-server pair phone")
    if not laptops:
        print("No laptop paired yet: rigsby-server pair laptop")
    server = RigsbyServer(args.host, args.port, model=args.model, max_steps=args.max_steps)
    print(f"Rigsby server listening on ws://{args.host}:{args.port} (phone: /ws/phone, laptops: /ws/laptop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def cmd_pair(args: argparse.Namespace) -> int:
    if args.role == "phone":
        if args.import_path:
            data = json.loads(Path(args.import_path).expanduser().read_text())
            key = crypto.unb64(data["key_b64"])
            print(f"Imported the phone key from {args.import_path}.")
        else:
            print("On the phone: Rigsby Operator → Pair with server, and enter the code it shows.")
            code = args.code or getpass.getpass("Pairing code: ")
            try:
                print("Deriving key…")
                key = crypto.derive_key(code)
            except crypto.PairingCodeError as e:
                print(e)
                return 1
        device = devices.add("phone", key, args.name or "phone")
        print(f"Phone paired (fingerprint {device.key_id}; it should match the phone). "
              "It connects once its server URL is set and the operator is running.")
        return 0
    code = crypto.generate_code()
    key = crypto.derive_key(code)
    device = devices.add("laptop", key, args.name or "laptop")
    print("On the laptop, run:")
    print("    rigsby connect <this server's URL>")
    print(f"and enter this code:  {code}   (fingerprint {device.key_id})")
    return 0


def cmd_devices(args: argparse.Namespace) -> int:
    found = devices.load()
    if not found:
        print("Nothing paired yet: rigsby-server pair phone | laptop")
    for d in found:
        print(f"{d.role:7} {d.key_id}  {d.name:20} paired {time.strftime('%Y-%m-%d %H:%M', time.localtime(d.paired_at))}")
    return 0


def cmd_unpair(args: argparse.Namespace) -> int:
    gone = devices.remove(args.key_id)
    print(f"Unpaired the {gone.role} {gone.key_id} ({gone.name})." if gone else f"No device {args.key_id}.")
    return 0 if gone else 1


def cmd_slack(args: argparse.Namespace) -> int:
    from rigsby_server.connectors import slack

    match args.action:
        case "setup":
            print("Asking Claude Code for the Slack connector's tools (takes ~10s)…")
            try:
                setup = slack.discover()
            except (slack.SlackError, Exception) as e:  # noqa: BLE001 (ReasoningError, missing CLI)
                print(f"Slack is not ready: {e}")
                return 1
            previous = slack.load_setup()
            if previous is not None:
                setup.signoff = previous.signoff
            path = slack.save_setup(setup)
            _print_slack_setup(setup)
            if not setup.usable:
                print("\nCould not find both a lookup tool and a message-sending tool; Slack stays off.")
                return 1
            print(f"\nSlack is on. Saved to {path}. Try: rigsby run \"tell Ravi on Slack I'm running late\"")
        case "signoff":
            setup = slack.load_setup()
            if setup is None:
                print("Slack is not set up yet: run `rigsby-server slack setup` first.")
                return 1
            if args.off:
                setup.signoff = ""
            elif args.text:
                setup.signoff = " ".join(args.text).strip()
            else:
                print(f"Sign-off: {setup.signoff or '(none)'}")
                return 0
            slack.save_setup(setup)
            print(f"Sign-off: {setup.signoff or '(none)'}")
        case "disable":
            setup = slack.load_setup()
            if setup is None:
                print("Slack is not set up.")
            else:
                setup.enabled = False
                slack.save_setup(setup)
                print("Slack is off; Rigsby will use the Slack app on the phone. `rigsby-server slack setup` turns it on.")
        case _:
            setup = slack.load_setup()
            if setup is None:
                print("Slack is not set up. Authorize Slack in claude.ai (Settings > Connectors), "
                      "then run: rigsby-server slack setup")
                return 1
            print(f"Slack: {'on' if setup.usable else 'off'}  ({slack.setup_path()})")
            _print_slack_setup(setup)
    return 0


def _print_slack_setup(setup) -> None:
    def names(tools):
        return ", ".join(t.split("__")[-1] for t in tools) or "(none)"

    print(f"  Lookups may use:    {names(setup.lookup_tools)}")
    print(f"  Sending may use:    {names(setup.send_tools)}")
    print(f"  Never allowed:      {names(setup.other_tools)}")
    print(f"  Sign-off:           {setup.signoff or '(none)'}")


def cmd_github(args: argparse.Namespace) -> int:
    from rigsby_server.connectors import github

    setup = github.load_setup()
    match args.action:
        case "setup":
            try:
                login = github.check_auth()
            except github.GitHubError as e:
                print(f"GitHub is not ready: {e}")
                return 1
            setup = setup or github.GitHubSetup()
            setup.enabled = True
            if args.repo is not None:
                setup.default_repo = args.repo.strip()
            path = github.save_setup(setup)
            print(f"GitHub is on, using gh as {login}. Saved to {path}.")
            print(f"  Default repository: {setup.default_repo or '(none: Rigsby asks or looks it up)'}")
            print('Try: rigsby run "run the deploy workflow on GitHub"')
        case "disable":
            if setup is None:
                print("GitHub is not set up.")
            else:
                setup.enabled = False
                github.save_setup(setup)
                print("GitHub is off. `rigsby-server github setup` turns it on again.")
        case _:
            if setup is None:
                print("GitHub is not set up. Sign in with `gh auth login`, then run: rigsby-server github setup")
                return 1
            print(f"GitHub: {'on' if setup.enabled else 'off'}  ({github.setup_path()})")
            print(f"  Default repository: {setup.default_repo or '(none)'}")
    return 0


def cmd_atlas(args: argparse.Namespace) -> int:
    from rigsby_server.connectors import atlas as ce

    setup = ce.load_setup()
    match args.action:
        case "setup":
            url = args.url or (setup.url if setup else "http://127.0.0.1:8000")
            token = args.token or getpass.getpass("Atlas API token (`atlas token`): ").strip()
            new = ce.AtlasSetup(url=url, token=token, enabled=True, verify_tls=not args.insecure)
            client = ce.AtlasClient(new)
            try:
                edges = client.health().get("edges")
                client.get("/stats")
            except ce.AtlasError as e:
                print(f"Atlas is not ready: {e}")
                return 1
            finally:
                client.close()
            path = ce.save_setup(new)
            print(f"Atlas is on ({url}, {edges:,} road edges). Saved to {path}.")
            print('Try: rigsby run "how much of Bengaluru have I explored?"')
            print("Rides are recorded by the Atlas app on the phone, which uploads them itself.")
        case "disable":
            if setup is None:
                print("Atlas is not set up.")
            else:
                setup.enabled = False
                ce.save_setup(setup)
                print("Atlas is off. `rigsby-server atlas setup` turns it on again.")
        case _:
            if setup is None:
                print("Atlas is not set up. Start it (`atlas serve`), then: rigsby-server atlas setup --url URL")
                return 1
            print(f"Atlas: {'on' if setup.enabled else 'off'} at {setup.url}  ({ce.setup_path()})")
            if setup.enabled:
                print(f"  {ce.Atlas(setup).stats().message}")
    return 0


def cmd_memory(args: argparse.Namespace) -> int:
    import os
    import subprocess

    from rigsby_server import memory

    match args.action:
        case "add":
            note = memory.add(" ".join(args.text))
            print(f"Noted: {note}")
        case "forget":
            print(f"Forgot: {memory.forget(args.number)}")
        case "edit":
            path = memory.path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
            return subprocess.call([os.environ.get("EDITOR", "open"), str(path)])
        case "path":
            print(memory.path())
        case _:
            notes = memory.notes()
            if not notes:
                print(f"No notes yet. Say \"remember …\" to Rigsby, or: rigsby-server memory add \"…\"  ({memory.path()})")
            for i, note in enumerate(notes, 1):
                print(f"{i:3}. {note}")
    return 0




def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rigsby-server", description="The Rigsby server: the agent your phone and laptop connect to.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="run the server")
    p.add_argument("--host", default="127.0.0.1",
                   help="address to listen on (default 127.0.0.1, behind nginx; 0.0.0.0 to test on your network)")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--model", help="Claude model alias or id for the Claude Code CLI (default: sonnet)")
    p.add_argument("--max-steps", type=int, default=25)
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("pair", help="pair the phone, or show a code to pair a laptop")
    p.add_argument("role", choices=["phone", "laptop"])
    p.add_argument("--code", help="the phone's pairing code (prompted if omitted)")
    p.add_argument("--import", dest="import_path", metavar="PAIRING_JSON",
                   help="reuse the key from an existing pairing.json (e.g. ~/.config/rigsby/pairing.json)")
    p.add_argument("--name", help="a name to recognise the device by")
    p.set_defaults(func=cmd_pair)

    sub.add_parser("devices", help="list paired devices").set_defaults(func=cmd_devices)
    p = sub.add_parser("unpair", help="forget a paired device")
    p.add_argument("key_id")
    p.set_defaults(func=cmd_unpair)

    p = sub.add_parser("slack", help="send Slack messages through Claude's Slack connector instead of the phone")
    ssub = p.add_subparsers(dest="action")
    ssub.add_parser("status", help="show whether Slack is on and which tools it may use (default)")
    ssub.add_parser("setup", help="find the connector's tools and turn Slack on (after authorizing it in claude.ai)")
    ssub.add_parser("disable", help="turn Slack off and use the phone's Slack app again")
    sp = ssub.add_parser("signoff", help="line added to every Slack message Rigsby sends")
    sp.add_argument("text", nargs="*", help="the sign-off; omit to show the current one")
    sp.add_argument("--off", action="store_true", help="stop adding a sign-off")
    p.set_defaults(func=cmd_slack)

    p = sub.add_parser("github", help="list and trigger GitHub Actions workflows with the gh CLI")
    gsub = p.add_subparsers(dest="action")
    gsub.add_parser("status", help="show whether GitHub is on (default)")
    g = gsub.add_parser("setup", help="check gh is signed in and turn GitHub on")
    g.add_argument("--repo", help="default repository (owner/name) when a command names none; '' clears it")
    gsub.add_parser("disable", help="turn GitHub off")
    p.set_defaults(func=cmd_github)

    p = sub.add_parser("atlas", help="connect Atlas (road familiarity and navigation)")
    csub = p.add_subparsers(dest="action")
    csub.add_parser("status", help="show whether Atlas is on (default)")
    c = csub.add_parser("setup", help="connect to a running Atlas server")
    c.add_argument("--url", help="e.g. http://127.0.0.1:8000")
    c.add_argument("--token", help="API token (prompted if omitted)")
    c.add_argument("--insecure", action="store_true", help="accept Atlas's self-signed HTTPS certificate")
    csub.add_parser("disable", help="turn Atlas off")
    p.set_defaults(func=cmd_atlas)

    p = sub.add_parser("memory", help="notes Rigsby keeps between runs")
    msub = p.add_subparsers(dest="action")
    msub.add_parser("list", help="show the notes (default)")
    m = msub.add_parser("add", help="add a note")
    m.add_argument("text", nargs="+")
    m = msub.add_parser("forget", help="remove a note by its number")
    m.add_argument("number", type=int)
    msub.add_parser("edit", help="open the memory file in $EDITOR")
    msub.add_parser("path", help="print where the memory file is")
    p.set_defaults(func=cmd_memory)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
