"""Profiles: each email on the allowlist is its own Rigsby profile on this server.

A profile is the devices signed in with that email: at most one phone and any number of laptops. Each
profile gets its own `ProfileHub` with everything that used to be the whole server: the phone's link,
the laptops, memory sync, runs (one at a time per profile), the shared clipboard, Claude Code jobs and
commands from the phone. Profiles never see each other's devices, memory, runs, jobs or clipboard;
only rooms (rooms.py) connect profiles, and only for the rooms they share.

Devices signed in before profiles existed (no email) form one legacy profile, "". No profile is
special: Slack, GitHub and Atlas use each profile's own keys, which stay on its laptops (runs.py asks
them for each run), so the server holds no one's keys.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

from rigsby_core import config, crypto
from rigsby_core.channel import Peer, RemoteError
from rigsby_core.connection import CommandError, OperatorAuthError, OperatorError, OperatorUnreachable
from rigsby_server import devices, profile
from rigsby_server.activity import Activity, LoggedPhone
from rigsby_server.clipboard import Clipboard
from rigsby_server.jobs import JobRelay, laptop_name
from rigsby_server.laptops import Laptops
from rigsby_server.phone_link import PhoneLink
from rigsby_server.phone_voice import PhoneAsker, PhoneVoice
from rigsby_server.run_relay import RunRelay
from rigsby_server.runs import Runs
from rigsby_server.sync import MemorySync

log = logging.getLogger("rigsby.server")

LEGACY = ""  # devices signed in before profiles (no email)


def profile_dir(email: str) -> str:
    """The folder name older servers used for a profile's runs: stable, and doesn't reveal the email."""
    return hashlib.sha256(email.encode()).hexdigest()[:16]


class ProfileHub:
    def __init__(self, email: str, *, activity: Activity, model: str | None, max_steps: int,
                 make_orchestrator: Callable[..., Any]):
        self.email = email
        self.activity = activity
        self.phone = PhoneLink()
        self.laptops = Laptops()
        self.sync = MemorySync(self.laptops, activity, phone=self.phone,
                               phone_paired=lambda: devices.phone(email) is not None,
                               seed_legacy=email == LEGACY)
        self.runs = Runs(self.phone, self.laptops, model=model, max_steps=max_steps,
                         make_orchestrator=make_orchestrator, activity=activity, sync=self.sync)
        self.runs.email = email
        self.run_relay = RunRelay(self.laptops, legacy_root=lambda: self.legacy_run_root)
        self.runs.relay = self.run_relay
        self.clipboard = Clipboard(self.laptops, self.phone, activity, email=email)
        self.jobs = JobRelay(self.laptops, self.phone, activity, email=email)
        self.runs.jobs = self.jobs
        self.voice = PhoneVoice(self.phone, self.runs)
        self.phone_asker = PhoneAsker(self.phone, activity)
        self.runs.phone_asker = self.phone_asker
        self.phone.on_event = self.phone_event
        self.on_phone_event: Callable[["ProfileHub", str], None] | None = None  # other nudges (rooms)

    # --- who -------------------------------------------------------------------------------------

    @property
    def legacy_run_root(self) -> Path:
        """Where older servers wrote this profile's runs. This server writes none; run_relay.py hands
        what is there to the profile's laptops and deletes it."""
        root = config.runs_dir()
        return root if self.email == LEGACY else root / "profiles" / profile_dir(self.email)

    # --- connections -----------------------------------------------------------------------------

    def serve_phone(self, ws, key: bytes, hello: dict[str, Any]) -> None:
        threading.Thread(target=self._sync_when_phone_connects, daemon=True, name="rigsby-memory-sync").start()
        self.phone.serve(ws, key, hello)

    def _sync_when_phone_connects(self) -> None:
        deadline = time.monotonic() + 10
        while not self.phone.connected and time.monotonic() < deadline:
            time.sleep(0.1)
        if self.phone.connected:
            self.sync.announce("phone")

    def phone_event(self, name: str) -> None:
        if self.email != LEGACY and not profile.allowed(self.email):
            return   # no longer allowed: it is being signed out (app.py)
        if name == "clipboard":
            self.clipboard.from_phone()
        elif name == "voice":
            self.voice.from_phone()
        elif name == "jobs":
            self.jobs.to_phone()
        elif name == "job_action":
            self.jobs.from_phone()
        elif name == "whatsapp_message":   # no content: the laptops offer to unlock the phone and show it
            self.laptops.broadcast("phone.message", {"app": "WhatsApp"})
        elif name == "answer":
            self.phone_asker.answered()
        elif self.on_phone_event is not None:
            self.on_phone_event(self, name)

    def laptop_methods(self, key_id: str, connection: Callable[[], Peer | None] = lambda: None) -> dict[str, Any]:
        return {
            "status": lambda p: self.status(),
            "run.start": lambda p: self.runs.start(p, key_id, connection()),
            "run.cancel": lambda p: self.runs.cancel(str(p.get("run_id", ""))),
            "run.status": lambda p: self.runs.status(str(p.get("run_id", ""))),
            "phone.call": self._phone_call,
            # Run history lives on the laptops now (run_relay.py); older laptops asking here get none.
            "runs.list": lambda p: [],
            "runs.get": lambda p: None,
            "runs.screenshot": lambda p: None,
            "runs.sync": lambda p: self.run_relay.sync(key_id),
            "sync.announce": lambda p: self.sync.announce(key_id, p),
            "clip.send": lambda p: self.clipboard.from_laptop(key_id, p),
            "jobs.create": lambda p: self.jobs.create(p, created_by=laptop_name(key_id), requester=key_id),
            "jobs.list": lambda p: self.jobs.list(),
            "jobs.cancel": self.jobs.cancel,
            "device.signout": lambda p: self._sign_out(key_id, connection()),
        }

    def _sign_out(self, key_id: str, peer: Peer | None) -> dict[str, Any]:
        """`rigsby signout`: forget this laptop's key; its other connections end, and it can't connect
        again until it signs in anew. Only the laptop itself can ask (it is the one authenticated)."""
        gone = devices.remove(key_id)
        for other in self.laptops._of(key_id):
            if other is not peer:
                other.close()
        if peer is not None:   # after the reply has gone out
            threading.Timer(0.5, peer.close).start()
        log.info("Laptop %s signed out", key_id)
        return {"removed": gone is not None}

    def laptop_event(self, key_id: str, name: str, p: dict[str, Any]) -> None:
        if name == "job.changed":
            self.jobs.changed(key_id, p)

    # --- answers ---------------------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        run = self.runs.current()
        return {
            "profile": self.email,
            "phone_paired": devices.phone(self.email) is not None,
            "phone": self.phone.health(),
            "laptops": self.laptops.connected(),
            "run": run.status_json() if run is not None else None,
        }

    def _phone_call(self, p: dict[str, Any]) -> dict[str, Any]:
        if devices.phone(self.email) is None:
            raise RemoteError("unreachable", "No phone is signed in to this profile (in Rigsby Operator: Sign in with email).")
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

    def close(self) -> None:
        self.phone.close()


class Profiles:
    """The profiles with a device connected (or connected before), created on first use."""

    def __init__(self, **hub_kwargs: Any):
        self._kwargs = hub_kwargs
        self._lock = threading.Lock()
        self._hubs: dict[str, ProfileHub] = {}
        self.on_new: Callable[[ProfileHub], None] | None = None

    def get(self, email: str) -> ProfileHub:
        with self._lock:
            hub = self._hubs.get(email)
            created = hub is None
            if created:
                hub = self._hubs[email] = ProfileHub(email, **self._kwargs)
        if created and self.on_new is not None:
            self.on_new(hub)
        return hub

    def for_device(self, role: str, key_id: str) -> ProfileHub | None:
        device = devices.find(role, key_id)
        return None if device is None else self.get(device.email)

    def all(self) -> list[ProfileHub]:
        with self._lock:
            return list(self._hubs.values())
