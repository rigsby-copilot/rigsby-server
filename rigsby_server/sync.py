"""Coordinating memory sync between the user's devices. The server stores none of it.

Each device keeps the memory in its own git repository (rigsby_client/memory_repo.py). When a device
announces a new head (`sync.announce`, after it commits or connects), the server brings every online
device to the same history, one transfer at a time:

    1. sync.state  -> {head, commits, conflict}      from every online device
    2. pick a device whose head differs from another's (not one waiting on a conflict)
    3. sync.bundle {exclude: its commits}  -> {bundle}   from the other device
    4. sync.apply  {bundle}                 -> {status}  on the first: up_to_date | fast_forward | merged | conflict
    5. repeat until all heads are equal (or only devices with a pending conflict differ)

Bundles pass through this process's memory only. Only one device merges at a time, so devices never
race to create different merge commits; the next round fast-forwards the others to the merge.

The phone (Rigsby Operator) takes part with a bare replica (memory/MemoryReplica.kt) over its sealed
commands (/memory/state, /memory/bundle, /memory/apply). It never edits the memory and never merges: a
history that diverged from it comes back "deferred", and a laptop merges it instead, after which the
phone fast-forwards. It lets a laptop recover the whole history when no other laptop is online.

A legacy memory.md on the server (from before devices held the memory) is handed to the first device
with an empty repository and then deleted, so the server ends up with no copy at all.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from rigsby_core import config
from rigsby_core.channel import ChannelClosed, RemoteError
from rigsby_core.connection import OperatorError

MAX_ROUNDS = 12
TIMEOUT_S = 60.0
PHONE = "phone"
PHONE_PATHS = {"sync.state": "/memory/state", "sync.bundle": "/memory/bundle", "sync.apply": "/memory/apply",
               "memory.read": "/memory/read"}
UNAVAILABLE = (ChannelClosed, RemoteError, TimeoutError, OperatorError)

log = logging.getLogger("rigsby.server")


def legacy_path():
    return config.config_dir() / "memory.md"


class MemorySync:
    def __init__(self, laptops, activity=None, phone=None, phone_paired=lambda: False, seed_legacy: bool = True):
        self.laptops = laptops
        self.activity = activity
        self.phone = phone                  # PhoneLink, when the phone takes part
        self.phone_paired = phone_paired
        self.seed_legacy = seed_legacy      # the server's old memory.md goes to an owner profile only
        self._lock = threading.Lock()

    # --- devices: laptops over their channel, the phone over its commands ------------------------

    def _devices(self) -> list[str]:
        online = list(self.laptops.connected())
        if self.phone is not None and self.phone.connected and self.phone_paired():
            online.append(PHONE)
        return online

    def _request(self, device: str, method: str, params: dict[str, Any] | None = None) -> Any:
        if device == PHONE:
            return self.phone.call(PHONE_PATHS[method], params or {}, timeout=TIMEOUT_S)
        return self.laptops.request(device, method, params or {}, timeout=TIMEOUT_S)

    def announce(self, key_id: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """A device changed its memory (or connected): converge now. Returns when done."""
        with self._lock:
            return self._converge()

    # --- one round of coordination at a time -----------------------------------------------------

    def _converge(self) -> dict[str, Any]:
        # devices: how many took part (online and answering), including the one that asked.
        outcome: dict[str, Any] = {"transfers": 0, "conflicts": [], "devices": 0}
        deferred: set[tuple[str, str]] = set()   # (source, target) pairs the target cannot merge
        for _ in range(MAX_ROUNDS):
            states = self._states()
            outcome["devices"] = max(outcome["devices"], len(states))
            if self._seed_legacy(states):
                continue
            pair = self._next_transfer(states, deferred)
            if pair is None:
                break
            source, target = pair
            status = self._transfer(source, target, states[target]["commits"])
            if status is None:
                break
            if status in ("deferred", "refused"):   # refused: a room copy that isn't the same room (rooms.py)
                deferred.add(pair)
                continue
            outcome["transfers"] += 1
            if status == "conflict":
                outcome["conflicts"].append(target)
                if self.activity is not None:
                    self.activity.memory_conflict()
            elif status in ("fast_forward", "merged") and self.activity is not None:
                self.activity.memory_synced(status)
        return outcome

    def _states(self) -> dict[str, dict[str, Any]]:
        states = {}
        for key_id in self._devices():
            try:
                state = self._request(key_id, "sync.state")
            except UNAVAILABLE as e:
                log.info("Memory state from %s unavailable: %s", key_id, e)
                continue
            if isinstance(state, dict):
                states[key_id] = state
        return states

    @staticmethod
    def _next_transfer(states: dict[str, dict[str, Any]],
                       deferred: set[tuple[str, str]] = frozenset()) -> tuple[str, str] | None:
        """(source, target): a device to pull into, and a device whose head it lacks. A device waiting on
        the user for a conflict neither receives nor gives history until it is resolved (otherwise the
        other side of the conflict would pull it and hit the same conflict)."""
        devices = sorted(k for k in states if not states[k].get("conflict"))
        for target in devices:
            t = states[target]
            have = set(t.get("commits") or [])
            for source in devices:
                head = states[source].get("head")
                if (source != target and head and head != t.get("head") and head not in have
                        and (source, target) not in deferred):
                    return source, target
        return None

    def _transfer(self, source: str, target: str, exclude: list[str]) -> str | None:
        try:
            reply = self._request(source, "sync.bundle", {"exclude": exclude})
            bundle = (reply or {}).get("bundle")
            if not bundle:
                return None
            result = self._request(target, "sync.apply", {"bundle": bundle})
        except UNAVAILABLE as e:
            log.info("Memory transfer %s -> %s failed: %s", source, target, e)
            return None
        status = str((result or {}).get("status", ""))
        log.info("Memory sync %s -> %s: %s", source, target, status)
        return status

    def _seed_legacy(self, states: dict[str, dict[str, Any]]) -> bool:
        path = legacy_path()
        laptops = sorted(k for k in states if k != PHONE)   # only a laptop can take it (it commits)
        if not self.seed_legacy or not path.exists() or not laptops:
            return False
        # The device adopts it (empty repository) or adds the notes it lacks (as one commit); either way
        # the next round shares it with the other devices.
        target = laptops[0]
        try:
            self._request(target, "sync.seed", {"text": path.read_text()})
        except UNAVAILABLE as e:
            log.info("Could not hand the server's old memory.md to %s: %s", target, e)
            return False
        path.unlink()
        log.info("Moved the server's memory.md to a device and deleted it here")
        return True
