"""`rigsby-server`: run the Rigsby server and manage who can sign in to it and what is set up on it.

    rigsby-server serve                     run the server (phone and laptops connect to it)
    rigsby-server profile [add|remove EMAIL] the emails that may sign devices in (codes are emailed)
    rigsby-server allowlist [on|off]        only those emails (on, the default), or any email (off)
    rigsby-server mail-test EMAIL           send a test code, to check the Resend setup
    rigsby-server devices | unpair KEY_ID   signed-in devices
    rigsby-server update [--restart]        update to the latest version (with uv)

Slack, GitHub and Atlas aren't set up here: each profile keeps its own keys on its laptops
(`rigsby slack|github|atlas` on a laptop), and the server holds none.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time

from rigsby_server import devices
from rigsby_server.app import DEFAULT_PORT, RigsbyServer


def cmd_serve(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    from rigsby_server import mail, profile

    if not profile.enabled():
        print("The allowlist is off: any email can sign in (rigsby-server allowlist on)")
    elif not profile.emails():
        print("No email can sign in yet: rigsby-server profile add you@example.com")
    if mail.from_env() is None:
        print("Sign-in codes cannot be emailed: set RESEND_API_KEY (or RIGSBY_MAIL=console to print them, for testing)")
    if not any(d.role == "phone" for d in devices.load()):
        print("No phone signed in yet: in Rigsby Operator, Sign in with email")
    if not any(d.role == "laptop" for d in devices.load()):
        print("No laptop signed in yet: on the laptop, rigsby setup")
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
            email = profile.add(args.email)
            print(f"{email} can now sign devices in, as its own profile.")
        elif args.action == "remove":
            print("Removed." if profile.remove(args.email) else "That email is not on the profile.")
            print("Devices it already signed in stay signed in; remove them with `rigsby-server unpair KEY_ID`.")
    except EnrollError as e:
        print(e.message)
        return 1
    emails = profile.emails()
    print("Emails that can sign in (each its own profile): " +
          (", ".join(emails) if emails else "none yet (rigsby-server profile add EMAIL)"))
    return 0


def cmd_allowlist(args: argparse.Namespace) -> int:
    from rigsby_server import profile

    listed = profile.emails()
    outside = [d for d in devices.load() if d.email and d.email not in listed]
    if args.state == "off":
        profile.set_enabled(False)
        print("The allowlist is off: any email can sign in now, each as its own profile.")
        return 0
    if args.state == "on":
        if outside and not profile.enabled():
            print("Turning the allowlist on signs these devices out (their data stays on them):")
            for d in outside:
                print(f"  {d.role:6} {d.name or d.key_id}  ({d.email})")
            if not args.yes and input("Turn it on? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Left off.")
                return 1
        profile.set_enabled(True)
        print("The allowlist is on: only these emails can sign in: " + (", ".join(listed) or "none yet"))
        if outside:
            print("Devices online are signed out within a few seconds; the others when they next connect.")
        return 0
    print(f"Allowlist: {'on' if profile.enabled() else 'off (any email can sign in)'}")
    print("On the list: " + (", ".join(listed) or "none"))
    if outside:
        verb = "would be signed out if you turn it on" if not profile.enabled() else "will be signed out when they connect"
        print(f"Devices of emails not on the list ({verb}):")
        for d in outside:
            print(f"  {d.role:6} {d.name or d.key_id}  ({d.email})")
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

    p = sub.add_parser("profile", help="the emails that may sign devices in (each its own profile)")
    psub = p.add_subparsers(dest="action")
    psub.add_parser("list", help="show them (default)")
    for action in ("add", "remove"):
        pa = psub.add_parser(action, help=f"{action} an email")
        pa.add_argument("email")
    p.set_defaults(func=cmd_profile, action=None)

    p = sub.add_parser("allowlist", help="only the emails on the list may sign in (on), or any email (off)")
    p.add_argument("state", nargs="?", choices=["on", "off"], help="omit to show it")
    p.add_argument("--yes", action="store_true", help="turn it on without asking, signing out who isn't listed")
    p.set_defaults(func=cmd_allowlist)

    p = sub.add_parser("mail-test", help="email a test sign-in code (checks RESEND_API_KEY and the sender domain)")
    p.add_argument("email")
    p.set_defaults(func=cmd_mail_test)

    sub.add_parser("devices", help="list signed-in devices").set_defaults(func=cmd_devices)
    p = sub.add_parser("unpair", help="sign a device out (forget its key)")
    p.add_argument("key_id")
    p.set_defaults(func=cmd_unpair)

    from rigsby_server.updater import add_parser as add_update_parser

    add_update_parser(sub)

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
