"""The Rigsby server process: WebSocket endpoints for the phone and laptops.

    GET /health      {"service": "rigsby-server", "phone_connected", "laptops"}  (no auth; for nginx/monitoring)
    GET /activity.json?after=SEQ  the redacted public activity log (activity.py) for the static page
    WS  /ws/phone    the Rigsby Operator app (handshake, then sealed commands; see phone_link.py)
    WS  /ws/laptop   the laptop client (handshake, then the sealed RPC channel; see rigsby_core/channel.py)
    WS  /ws/enroll   sign a device in with an emailed code (enrollment.py; rigsby_core/enroll.py)

Plain ws:// on its own port; in production nginx terminates TLS in front of it (deploy/). Every
message is also sealed with the device's pairing key, so TLS is not what keeps commands safe.

Each email on the allowlist is its own profile (profiles.py): a connection is handed to the profile
of the device that made it, and everything below is scoped to that profile.

Requests a laptop may make:
    status                                     phone, run and connector state
    run.start {objective, spoken?, selected_text?, source?, previous?, model?, max_steps?} -> {run_id}
    run.cancel {run_id}      run.status {run_id}
    phone.call {path, payload?, binary?, retries?, timeout?} -> {data} | {meta, data_b64}
    runs.sync                this laptop connected: copy run history between it and the other laptops (run_relay.py)
    runs.list / runs.get / runs.screenshot   answer nothing: run history is on the laptops
    sync.announce            this laptop's memory changed or it connected: sync the devices (sync.py)
    clip.send {text}         share text with the other devices' clipboards (clipboard.py)
    jobs.create {prompt, laptop?, folder?, run_at?}   jobs.list   jobs.cancel {id}   (jobs.py)
Events a laptop sends: job.changed {job}.
Events and requests the server sends: ui.info, ui.decision, ui.result, run.finished; ui.confirm, ui.ask;
clip.received; job.changed; and to a laptop with Claude Code jobs.access, job.add, jobs.list, job.cancel.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from http import HTTPStatus
from typing import Any, Callable

from websockets.sync.server import ServerConnection, serve

from rigsby_core.channel import Peer, RemoteError
from rigsby_core.connection import OperatorError
from rigsby_core.handshake import CLOSE_UNAUTHORIZED, HandshakeError, server_side
from rigsby_server import devices, profile
from rigsby_server import mail
from rigsby_server.activity import Activity
from rigsby_server.enrollment import Enrollment
from rigsby_server.profiles import LEGACY, ProfileHub, Profiles
from rigsby_server.rooms import RoomRegistry
from rigsby_server.runs import default_orchestrator

DEFAULT_PORT = 8770
MAX_MESSAGE = 32 * 1024 * 1024  # screenshots
ROLES = {"/ws/phone": "phone", "/ws/laptop": "laptop"}
ENROLL_PATH = "/ws/enroll"

log = logging.getLogger("rigsby.server")

ALLOWLIST_CHECK_S = 3.0
NOT_ALLOWED = ("This Rigsby server now lets only the people on its allowlist sign in, and your email isn't "
               "on it, so this device was signed out. Your memory and data stay on it.")


class RigsbyServer:
    """Sign-in, the public activity log, and each connection handed to its device's profile (profiles.py)."""

    def __init__(self, host: str = "0.0.0.0", port: int = DEFAULT_PORT, *, model: str | None = None,
                 max_steps: int = 25, make_orchestrator: Callable[..., Any] = default_orchestrator,
                 mailer: Any = "env"):
        self.host = host
        self.port = port
        self.activity = Activity()
        self.enrollment = Enrollment(mail.from_env() if mailer == "env" else mailer, self.activity)
        self.profiles = Profiles(activity=self.activity, model=model, max_steps=max_steps,
                                 make_orchestrator=make_orchestrator)
        self.rooms = RoomRegistry(self.profiles, self.activity)
        self.profiles.on_new = self._new_profile
        self.legacy = self.profiles.get(LEGACY)
        self._server = None
        self._thread: threading.Thread | None = None
        self._guard_stop = threading.Event()

    def _new_profile(self, hub: ProfileHub) -> None:
        """Called once per profile, when it is first used: the phone's room screen (rooms.py)."""

        def phone_event(hub: ProfileHub, name: str) -> None:
            if name == "rooms":
                self.rooms.to_phone(hub)
            elif name == "room_action":
                self.rooms.from_phone(hub)

        hub.on_phone_event = phone_event

    # The legacy profile's parts, under the names they had when the server served one profile (tests,
    # and servers whose devices signed in before profiles existed).
    phone = property(lambda self: self.legacy.phone)
    laptops = property(lambda self: self.legacy.laptops)
    runs = property(lambda self: self.legacy.runs)
    sync = property(lambda self: self.legacy.sync)
    clipboard = property(lambda self: self.legacy.clipboard)
    jobs = property(lambda self: self.legacy.jobs)
    voice = property(lambda self: self.legacy.voice)
    phone_asker = property(lambda self: self.legacy.phone_asker)

    def profile(self, email: str) -> ProfileHub:
        return self.profiles.get(email)

    # --- lifecycle --------------------------------------------------------------------------------

    def start(self) -> "RigsbyServer":
        self._server = serve(self._handle, self.host, self.port, process_request=self._process_request,
                             max_size=MAX_MESSAGE, ping_interval=25, ping_timeout=20)
        self.port = self._server.socket.getsockname()[1]
        self._thread = threading.Thread(target=self._server.serve_forever, name="rigsby-server", daemon=True)
        self._thread.start()
        threading.Thread(target=self._guard_allowlist, name="rigsby-allowlist", daemon=True).start()
        return self

    def serve_forever(self) -> None:
        self.start()
        assert self._thread is not None
        try:
            while self._thread.is_alive():
                self._thread.join(1.0)
        finally:
            self.stop()

    def stop(self) -> None:
        self._guard_stop.set()
        if self._server is not None:
            self._server.shutdown()
            self._server = None
        for hub in self.profiles.all():
            hub.close()

    # --- HTTP and connections -------------------------------------------------------------------

    def _counts(self) -> dict[str, Any]:
        """Across every profile, as numbers only (the public endpoints say nothing about who)."""
        hubs = self.profiles.all()
        return {"phone_connected": any(h.phone.connected for h in hubs),
                "laptops": sum(len(h.laptops.connected()) for h in hubs)}

    def _process_request(self, connection: ServerConnection, request):
        path = request.path.split("?", 1)[0]
        if path == "/health":
            body = json.dumps({"service": "rigsby-server", **self._counts()})
            response = connection.respond(HTTPStatus.OK, body + "\n")
            response.headers["Content-Type"] = "application/json"
            return response
        if path == "/activity.json":
            return self._activity_response(connection, request)
        if path not in ROLES and path != ENROLL_PATH:
            return connection.respond(HTTPStatus.NOT_FOUND, "not found\n")
        return None  # continue with the WebSocket handshake

    def _handle(self, ws: ServerConnection) -> None:
        path = ws.request.path.split("?", 1)[0]
        if path == ENROLL_PATH:
            self.enrollment.handle(ws)
            return
        role = ROLES[path]
        found: list[devices.Device] = []   # the device, looked up once during the handshake

        def key_for(key_id: str) -> bytes | None:
            device = devices.find(role, key_id)
            if device is not None:
                found.append(device)
            return device.key if device is not None else None

        try:
            key, hello, challenge = server_side(ws, role, key_for)
        except HandshakeError as e:
            log.warning("Refused a %s connection from %s: %s", role, ws.remote_address, e)
            self.activity.refused(role)
            ws.close(CLOSE_UNAUTHORIZED, str(e)[:120])
            return
        key_id = str(hello.get("key_id"))
        hub = self.profiles.get(found[-1].email)
        if hub.email != LEGACY and not profile.allowed(hub.email):
            # Signed in while the allowlist was off, and it's on now: sign it out once it's connected.
            threading.Thread(target=self._sign_out_when_connected, args=(hub, role, key_id), daemon=True,
                             name="rigsby-sign-out").start()
        log.info("%s %s connected from %s", role.capitalize(), key_id, ws.remote_address)
        self.activity.connected(role)
        try:
            if role == "phone":
                hub.serve_phone(ws, key, hello)
            else:
                this: list[Peer] = []  # the connection, for the handlers (a run's questions go back to it)
                peer = Peer(ws, key, challenge, sending="down", receiving="up",
                            handlers=self._laptop_handlers(hub, key_id, lambda: this[0] if this else None),
                            on_event=lambda name, p: hub.laptop_event(key_id, name, p))
                this.append(peer)
                hub.laptops.attach(key_id, peer)
                try:
                    peer.run()
                finally:
                    hub.laptops.detach(key_id, peer)
                    self._laptop_gone(hub, key_id)
        finally:
            log.info("%s %s disconnected", role.capitalize(), key_id)
            self.activity.disconnected(role)

    # --- the allowlist ------------------------------------------------------------------------------

    def _guard_allowlist(self) -> None:
        """`rigsby-server allowlist on` runs in another process: notice it here within a few seconds and
        sign out the connected devices whose email is no longer allowed. A device that is offline then
        is signed out when it next connects."""
        while not self._guard_stop.wait(ALLOWLIST_CHECK_S):
            try:
                self.enforce_allowlist()
            except Exception:  # noqa: BLE001 - keep guarding
                log.exception("Checking the allowlist failed")

    def enforce_allowlist(self) -> int:
        """Sign out every connected device of a profile that may no longer sign in; how many."""
        count = 0
        for hub in self.profiles.all():
            if hub.email == LEGACY or profile.allowed(hub.email):
                continue
            for key_id in hub.laptops.connected():
                self.sign_out(hub, "laptop", key_id)
                count += 1
            if hub.phone.connected:
                phone = devices.phone(hub.email)
                self.sign_out(hub, "phone", phone.key_id if phone else "")
                count += 1
        return count

    def sign_out(self, hub: ProfileHub, role: str, key_id: str) -> None:
        """Forget the device's key, tell the device it is signed out (it deletes its key and keeps its data),
        and end its connections. The key goes first, so by the time the device hears it, it is already
        invalid."""
        message = {"reason": NOT_ALLOWED}
        if key_id:
            devices.remove(key_id)
        if role == "laptop":
            peers = hub.laptops._of(key_id)
            for peer in peers:
                try:
                    peer.notify("account.signed_out", message)
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(0.5)   # let the notice go out before the connection ends
            for peer in peers:
                peer.close()
        else:
            try:
                hub.phone.call("/account/signed_out", message, timeout=10)
            except OperatorError:
                pass
            hub.phone.close()
        log.info("Signed out a %s whose email is not on the allowlist", role)

    def _sign_out_when_connected(self, hub: ProfileHub, role: str, key_id: str) -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if (key_id in hub.laptops.connected()) if role == "laptop" else hub.phone.connected:
                self.sign_out(hub, role, key_id)
                return
            time.sleep(0.05)

    def _laptop_gone(self, hub: ProfileHub, key_id: str) -> None:
        """A laptop connection ended: forget the rooms it announced, once it has no connection left."""
        self.rooms.gone(hub, key_id)

    # --- laptop requests --------------------------------------------------------------------------

    def _activity_response(self, connection: ServerConnection, request):
        query = request.path.split("?", 1)[1] if "?" in request.path else ""
        after = 0
        for part in query.split("&"):
            if part.startswith("after="):
                try:
                    after = max(0, int(part[len("after="):]))
                except ValueError:
                    pass
        running = any(h.runs.current() is not None for h in self.profiles.all())
        body = json.dumps({"boot": self.activity.boot, **self._counts(), "running": running,
                           "events": self.activity.since(after)})
        response = connection.respond(HTTPStatus.OK, body + "\n")
        response.headers["Content-Type"] = "application/json"
        response.headers["Cache-Control"] = "no-store"
        return response

    def _laptop_handlers(self, hub: ProfileHub, key_id: str, connection=lambda: None) -> dict[str, Any]:
        handlers = {**hub.laptop_methods(key_id, connection), **self._extra_laptop_methods(hub, key_id)}

        def logged(method: str, handler):
            def run(p: dict[str, Any]):
                if hub.email != LEGACY and not profile.allowed(hub.email):   # until it is signed out
                    raise RemoteError("not_allowed", NOT_ALLOWED)
                self.activity.laptop_request(method, p)
                return handler(p)
            return run

        return {method: logged(method, handler) for method, handler in handlers.items()}

    def _extra_laptop_methods(self, hub: ProfileHub, key_id: str) -> dict[str, Any]:
        """Requests that reach beyond the laptop's profile: only through a room it presented (rooms.py)."""
        return {
            "rooms.announce": lambda p: self.rooms.announce(hub, key_id, p),
            "rooms.check": lambda p: self.rooms.check(hub, key_id, p),
            "rooms.claim": lambda p: self.rooms.claim(hub, key_id, p),
            "room.sync": lambda p: self.rooms.sync(hub, key_id, p),
        }

    def status(self) -> dict[str, Any]:
        return self.legacy.status()
