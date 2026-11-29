"""The Rigsby server process: WebSocket endpoints for the phone and laptops.

    GET /health      {"service": "rigsby-server", "phone_connected", "laptops"}  (no auth; for nginx/monitoring)
    GET /activity.json?after=SEQ  the redacted public activity log (activity.py) for the static page
    WS  /ws/phone    the Rigsby Operator app (handshake, then sealed commands; see phone_link.py)
    WS  /ws/laptop   the laptop client (handshake, then the sealed RPC channel; see rigsby_core/channel.py)
    WS  /ws/enroll   sign a device in with an emailed code (enrollment.py; rigsby_core/enroll.py)

Plain ws:// on its own port; in production nginx terminates TLS in front of it (deploy/). Every
message is also sealed with the device's pairing key, so TLS is not what keeps commands safe.

Requests a laptop may make:
    status                                     phone, run and connector state
    run.start {objective, spoken?, selected_text?, source?, previous?, model?, max_steps?} -> {run_id}
    run.cancel {run_id}      run.status {run_id}
    phone.call {path, payload?, binary?, retries?, timeout?} -> {data} | {meta, data_b64}
    runs.list {limit?}   runs.get {id}   runs.screenshot {id, name}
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

from rigsby_server.clipboard import Clipboard
from rigsby_server import history
from rigsby_server.connectors.atlas import Atlas
from rigsby_server.connectors.github import GitHub
from rigsby_server.connectors.slack import SlackConnector
from rigsby_core.channel import Peer, RemoteError
from rigsby_core import crypto
from rigsby_core.connection import CommandError, OperatorAuthError, OperatorError, OperatorUnreachable
from rigsby_core.handshake import CLOSE_UNAUTHORIZED, HandshakeError, server_side
from rigsby_server import devices
from rigsby_server import mail
from rigsby_server.enrollment import Enrollment
from rigsby_server.jobs import JobRelay, laptop_name
from rigsby_server.phone_voice import PhoneAsker, PhoneVoice
from rigsby_server.sync import MemorySync
from rigsby_server.activity import Activity, LoggedPhone
from rigsby_server.laptops import Laptops
from rigsby_server.phone_link import PhoneLink
from rigsby_server.runs import Runs, default_orchestrator

DEFAULT_PORT = 8770
MAX_MESSAGE = 32 * 1024 * 1024  # screenshots
ROLES = {"/ws/phone": "phone", "/ws/laptop": "laptop"}
ENROLL_PATH = "/ws/enroll"

log = logging.getLogger("rigsby.server")


class RigsbyServer:
    def __init__(self, host: str = "0.0.0.0", port: int = DEFAULT_PORT, *, model: str | None = None,
                 max_steps: int = 25, make_orchestrator: Callable[..., Any] = default_orchestrator,
                 mailer: Any = "env"):
        self.host = host
        self.port = port
        self.phone = PhoneLink()
        self.laptops = Laptops()
        self.activity = Activity()
        self.enrollment = Enrollment(mail.from_env() if mailer == "env" else mailer, self.activity)
        self.sync = MemorySync(self.laptops, self.activity, phone=self.phone,
                               phone_paired=lambda: devices.phone() is not None)
        self.runs = Runs(self.phone, self.laptops, model=model, max_steps=max_steps,
                         make_orchestrator=make_orchestrator, activity=self.activity, sync=self.sync)
        self.clipboard = Clipboard(self.laptops, self.phone, self.activity)
        self.jobs = JobRelay(self.laptops, self.phone, self.activity)
        self.runs.jobs = self.jobs
        self.voice = PhoneVoice(self.phone, self.runs)
        self.phone_asker = PhoneAsker(self.phone, self.activity)
        self.runs.phone_asker = self.phone_asker
        self.phone.on_event = self._phone_event
        self._server = None
        self._thread: threading.Thread | None = None

    def _phone_event(self, name: str) -> None:
        if name == "clipboard":
            self.clipboard.from_phone()
        elif name == "voice":
            self.voice.from_phone()
        elif name == "jobs":
            self.jobs.to_phone()
        elif name == "job_action":
            self.jobs.from_phone()
        elif name == "answer":
            self.phone_asker.answered()

    # --- lifecycle --------------------------------------------------------------------------------

    def start(self) -> "RigsbyServer":
        self._server = serve(self._handle, self.host, self.port, process_request=self._process_request,
                             max_size=MAX_MESSAGE, ping_interval=25, ping_timeout=20)
        self.port = self._server.socket.getsockname()[1]
        self._thread = threading.Thread(target=self._server.serve_forever, name="rigsby-server", daemon=True)
        self._thread.start()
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
        if self._server is not None:
            self._server.shutdown()
            self._server = None
        self.phone.close()

    # --- HTTP and connections -------------------------------------------------------------------

    def _process_request(self, connection: ServerConnection, request):
        path = request.path.split("?", 1)[0]
        if path == "/health":
            body = json.dumps({"service": "rigsby-server", "phone_connected": self.phone.connected,
                               "laptops": len(self.laptops.connected())})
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
        try:
            key, hello, challenge = server_side(ws, role, lambda key_id: _key(role, key_id))
        except HandshakeError as e:
            log.warning("Refused a %s connection from %s: %s", role, ws.remote_address, e)
            self.activity.refused(role)
            ws.close(CLOSE_UNAUTHORIZED, str(e)[:120])
            return
        key_id = str(hello.get("key_id"))
        log.info("%s %s connected from %s", role.capitalize(), key_id, ws.remote_address)
        self.activity.connected(role)
        try:
            if role == "phone":
                threading.Thread(target=self._sync_when_phone_connects, daemon=True, name="rigsby-memory-sync").start()
                self.phone.serve(ws, key, hello)
            else:
                this: list[Peer] = []  # the connection, for the handlers (a run's questions go back to it)
                peer = Peer(ws, key, challenge, sending="down", receiving="up",
                            handlers=self._laptop_handlers(key_id, lambda: this[0] if this else None),
                            on_event=lambda name, p: self._laptop_event(key_id, name, p))
                this.append(peer)
                self.laptops.attach(key_id, peer)
                try:
                    peer.run()
                finally:
                    self.laptops.detach(key_id, peer)
        finally:
            log.info("%s %s disconnected", role.capitalize(), key_id)
            self.activity.disconnected(role)

    def _sync_when_phone_connects(self) -> None:
        deadline = time.monotonic() + 10
        while not self.phone.connected and time.monotonic() < deadline:
            time.sleep(0.1)
        if self.phone.connected:
            self.sync.announce("phone")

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
        body = json.dumps({"boot": self.activity.boot, "phone_connected": self.phone.connected, "laptops": len(self.laptops.connected()),
                           "running": self.runs.current() is not None, "events": self.activity.since(after)})
        response = connection.respond(HTTPStatus.OK, body + "\n")
        response.headers["Content-Type"] = "application/json"
        response.headers["Cache-Control"] = "no-store"
        return response

    def _laptop_handlers(self, key_id: str, connection=lambda: None) -> dict[str, Any]:
        handlers = self._laptop_methods(key_id, connection)

        def logged(method: str, handler):
            def run(p: dict[str, Any]):
                self.activity.laptop_request(method, p)
                return handler(p)
            return run

        return {method: logged(method, handler) for method, handler in handlers.items()}

    def _laptop_methods(self, key_id: str, connection=lambda: None) -> dict[str, Any]:
        return {
            "status": lambda p: self.status(),
            "run.start": lambda p: self.runs.start(p, key_id, connection()),
            "run.cancel": lambda p: self.runs.cancel(str(p.get("run_id", ""))),
            "run.status": lambda p: self.runs.status(str(p.get("run_id", ""))),
            "phone.call": self._phone_call,
            "runs.list": lambda p: history.list_runs(int(p.get("limit") or history.MAX_RUNS)),
            "runs.get": lambda p: history.read_run(str(p.get("id", ""))),
            "runs.screenshot": self._screenshot,
            "sync.announce": lambda p: self.sync.announce(key_id, p),
            "clip.send": lambda p: self.clipboard.from_laptop(key_id, p),
            "jobs.create": lambda p: self.jobs.create(p, created_by=laptop_name(key_id), requester=key_id),
            "jobs.list": lambda p: self.jobs.list(),
            "jobs.cancel": self.jobs.cancel,
        }

    def _laptop_event(self, key_id: str, name: str, p: dict[str, Any]) -> None:
        if name == "job.changed":
            self.jobs.changed(key_id, p)

    def status(self) -> dict[str, Any]:
        run = self.runs.current()
        slack, github, atlas = SlackConnector.from_config(), GitHub.from_config(), Atlas.from_config()
        return {
            "phone_paired": devices.phone() is not None,
            "phone": self.phone.health(),
            "laptops": self.laptops.connected(),
            "run": run.status_json() if run is not None else None,
            "connectors": {"slack": slack is not None, "github": github is not None, "atlas": atlas is not None},
        }

    def _phone_call(self, p: dict[str, Any]) -> dict[str, Any]:
        if devices.phone() is None:
            raise RemoteError("unreachable", "No phone is signed in to the Rigsby server (in Rigsby Operator: Sign in with email).")
        binary = bool(p.get("binary"))
        try:
            result = LoggedPhone(self.phone, self.activity, "Laptop").call(
                str(p["path"]), p.get("payload") or {}, binary=binary, retries=int(p.get("retries") or 0),
                timeout=p.get("timeout"))
        except CommandError as e:
            raise RemoteError("command", e.message, e.code) from e
        except OperatorUnreachable as e:
            raise RemoteError("unreachable", str(e)) from e
        except OperatorAuthError as e:
            raise RemoteError("auth", str(e)) from e
        except OperatorError as e:
            raise RemoteError("operator", str(e)) from e
        if binary:
            meta, data = result
            return {"meta": meta, "data_b64": crypto.b64(data)}
        return {"data": result}

    def _screenshot(self, p: dict[str, Any]) -> dict[str, Any] | None:
        data = history.screenshot(str(p.get("id", "")), str(p.get("name", "")))
        return None if data is None else {"data_b64": crypto.b64(data)}


def _key(role: str, key_id: str) -> bytes | None:
    device = devices.find(role, key_id)
    return device.key if device is not None else None
