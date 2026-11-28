"""`rigsby-server`: run the Rigsby server and manage who can sign in to it and what is set up on it.

    rigsby-server serve                     run the server (phone and laptops connect to it)
    rigsby-server profile [add|remove EMAIL] the emails that may sign devices in (codes are emailed)
    rigsby-server mail-test EMAIL           send a test code, to check the Resend setup
    rigsby-server devices | unpair KEY_ID   signed-in devices
    rigsby-server slack|github|atlas|memory  connectors and notes (they run here, with the agent)
"""

from __future__ import annotations

import argparse
import getpass
import logging
import sys
import time

from rigsby_server import devices
from rigsby_server.app import DEFAULT_PORT, RigsbyServer


def cmd_serve(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    from rigsby_server import mail, profile

    if not profile.emails():
        print("No email can sign in yet: rigsby-server profile add you@example.com")
    if mail.from_env() is None:
        print("Sign-in codes cannot be emailed: set RESEND_API_KEY (or RIGSBY_MAIL=console to print them, for testing)")
    if devices.phone() is None:
        print("No phone signed in yet: in Rigsby Operator, Sign in with email")
    if not any(d.role == "laptop" for d in devices.load()):
        print("No laptop signed in yet: on the laptop, rigsby connect <this server's URL>")
    server = RigsbyServer(args.host, args.port, model=args.model, max_steps=args.max_steps)
    print(f"Rigsby server listening on ws://{args.host}:{args.port} (phone: /ws/phone, laptops: /ws/laptop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def cmd_profile(args: argparse.Namespace) -> int:
    from rigsby_core.enroll import EnrollError
    from rigsby_server import profile

    try:
        if args.action == "add":
            print(f"{profile.add(args.email)} can now sign devices in.")
        elif args.action == "remove":
            print("Removed." if profile.remove(args.email) else "That email is not on the profile.")
            print("Devices it already signed in stay signed in; remove them with `rigsby-server unpair KEY_ID`.")
    except EnrollError as e:
        print(e.message)
        return 1
    emails = profile.emails()
    print("Emails that can sign in: " + (", ".join(emails) if emails else "none yet (rigsby-server profile add EMAIL)"))
    return 0


def cmd_mail_test(args: argparse.Namespace) -> int:
    from rigsby_core.enroll import new_code
    from rigsby_server import mail

    mailer = mail.from_env()
    if mailer is None:
        print("No mailer: set RESEND_API_KEY (e.g. in /etc/rigsby/env), or RIGSBY_MAIL=console.")
        return 1
    try:
        mailer.send_code(args.email, new_code(), "laptop", 10)
    except mail.MailError as e:
        print(f"Not sent: {e}")
        return 1
    print(f"Sent a test code to {args.email} (it signs nothing in).")
    return 0


def cmd_devices(args: argparse.Namespace) -> int:
    found = devices.load()
    if not found:
        print("No devices yet: sign the phone and laptops in with an emailed code.")
    for d in found:
        when = time.strftime('%Y-%m-%d %H:%M', time.localtime(d.paired_at))
        print(f"{d.role:7} {d.key_id}  {d.name:20} {d.email or '(pairing code)':28} since {when}")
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

    p = sub.add_parser("profile", help="the emails that may sign devices in")
    psub = p.add_subparsers(dest="action")
    psub.add_parser("list", help="show them (default)")
    for action in ("add", "remove"):
        pa = psub.add_parser(action, help=f"{action} an email")
        pa.add_argument("email")
    p.set_defaults(func=cmd_profile, action=None)

    p = sub.add_parser("mail-test", help="email a test sign-in code (checks RESEND_API_KEY and the sender domain)")
    p.add_argument("email")
    p.set_defaults(func=cmd_mail_test)

    sub.add_parser("devices", help="list signed-in devices").set_defaults(func=cmd_devices)
    p = sub.add_parser("unpair", help="sign a device out (forget its key)")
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
