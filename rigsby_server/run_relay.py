"""Run history lives on the laptops; the server only passes it between them and keeps nothing.

When a run ends, its task (steps, summary) and the screenshots it took, held in memory during the run,
are sent to every connected laptop of the profile, then dropped. A laptop that was offline catches up
when it connects (`runs.sync`): the server compares its history with each other connected laptop's and
streams the missing runs across, one request at a time, without writing anything.

Laptop methods (client/rigsby_client/run_history.py):

    runs.store {id, task}             keep this run (task.json)
    runs.shot {id, name, data_b64}    one of its screenshots (step_NN.png)
    runs.index {limit}       -> {ids}           the runs this laptop has, newest first
    runs.fetch {id}          -> {task, shots}   one run, with its screenshots' names
    runs.fetch_shot {id, name} -> {data_b64}

Run folders that older servers wrote to disk are handed to the first laptop of their profile that syncs,
then deleted here.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
from pathlib import Path
from typing import Any, Callable

from rigsby_core import crypto
from rigsby_core.channel import ChannelClosed, RemoteError

log = logging.getLogger("rigsby.server")

RUN_ID = re.compile(r"^\d{8}-\d{6}$")
SHOT = re.compile(r"^step_\d{2,}\.png$")
MAX_RUNS = 300
TIMEOUT_S = 60.0
UNAVAILABLE = (ChannelClosed, RemoteError, TimeoutError, OSError)


class RunRelay:
    def __init__(self, laptops, legacy_root: Callable[[], Path | None] = lambda: None):
        self.laptops = laptops
        self.legacy_root = legacy_root   # this profile's run folder from before (written by older servers)
        self._lock = threading.Lock()

    # --- a run just ended ------------------------------------------------------------------------

    def deliver(self, run_id: str, task: dict[str, Any], screenshots: dict[str, bytes]) -> None:
        """Hands the run to every connected laptop (in the background), then forgets it."""
        laptops = list(self.laptops.connected())

        def send() -> None:
            for key_id in laptops:
                self._store(key_id, run_id, task, lambda name: screenshots.get(name), sorted(screenshots))

        threading.Thread(target=send, daemon=True, name="rigsby-run-relay").start()

    # --- a laptop connected: catch up --------------------------------------------------------------

    def sync(self, key_id: str) -> dict[str, Any]:
        threading.Thread(target=self._sync, args=(key_id,), daemon=True, name="rigsby-run-sync").start()
        return {"started": True}

    def _sync(self, key_id: str) -> None:
        with self._lock:
            self._hand_over_legacy(key_id)
            mine = self._index(key_id)
            if mine is None:
                return  # an older laptop without run history
            for other in self.laptops.connected():
                if other == key_id:
                    continue
                theirs = self._index(other)
                if theirs is None:
                    continue
                for run_id in sorted(set(theirs) - set(mine), reverse=True):
                    if self._copy(other, key_id, run_id):
                        mine.append(run_id)
                for run_id in sorted(set(mine) - set(theirs), reverse=True):
                    self._copy(key_id, other, run_id)

    def _index(self, key_id: str) -> list[str] | None:
        try:
            reply = self.laptops.request(key_id, "runs.index", {"limit": MAX_RUNS}, timeout=TIMEOUT_S)
        except UNAVAILABLE:
            return None
        return [str(i) for i in (reply or {}).get("ids", []) if RUN_ID.match(str(i))][:MAX_RUNS]

    def _copy(self, source: str, target: str, run_id: str) -> bool:
        try:
            found = self.laptops.request(source, "runs.fetch", {"id": run_id}, timeout=TIMEOUT_S)
        except UNAVAILABLE:
            return False
        if not found or not isinstance(found.get("task"), dict):
            return False

        def shot(name: str) -> bytes | None:
            try:
                reply = self.laptops.request(source, "runs.fetch_shot", {"id": run_id, "name": name}, timeout=TIMEOUT_S)
            except UNAVAILABLE:
                return None
            return crypto.unb64(reply["data_b64"]) if reply and reply.get("data_b64") else None

        names = [str(n) for n in found.get("shots") or [] if SHOT.match(str(n))]
        return self._store(target, run_id, found["task"], shot, names)

    def _store(self, key_id: str, run_id: str, task: dict[str, Any], shot: Callable[[str], bytes | None],
               names: list[str]) -> bool:
        try:
            self.laptops.request(key_id, "runs.store", {"id": run_id, "task": task}, timeout=TIMEOUT_S)
            for name in names:
                data = shot(name)
                if data is not None:
                    self.laptops.request(key_id, "runs.shot", {"id": run_id, "name": name, "data_b64": crypto.b64(data)},
                                         timeout=TIMEOUT_S)
        except UNAVAILABLE as e:
            log.info("Run history not passed to a laptop: %s", type(e).__name__)
            return False
        return True

    # --- what older servers kept on disk -----------------------------------------------------------

    def _hand_over_legacy(self, key_id: str) -> None:
        root = self.legacy_root()
        if root is None or not root.is_dir():
            return
        for d in sorted((p for p in root.iterdir() if p.is_dir() and RUN_ID.match(p.name)), reverse=True):
            try:
                task = json.loads((d / "task.json").read_text())
            except (OSError, ValueError):
                task = None
            if isinstance(task, dict):
                names = sorted(p.name for p in d.iterdir() if SHOT.match(p.name))
                if not self._store(key_id, d.name, task, lambda name, d=d: (d / name).read_bytes(), names):
                    return  # the laptop can't take it (offline, or too old): keep it for the next one
            shutil.rmtree(d, ignore_errors=True)
        log.info("Handed this server's old run history to a laptop and deleted it here")
