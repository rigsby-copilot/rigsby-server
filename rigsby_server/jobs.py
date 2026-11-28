"""The server's Claude Code jobs: what is queued, where each runs, and how it ended.

Kept in config_dir()/server/jobs.json (mode 0600: prompts and results are private) so queued and
scheduled jobs survive a restart. Finished jobs are kept until there are more than MAX_FINISHED.
See rigsby_core/models/job.py for the job itself and scheduler.py for who runs what.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from rigsby_core import config
from rigsby_core.models.job import ACTIVE, ASSIGNED, FINISHED, QUEUED, RUNNING, Job

MAX_FINISHED = 200


def jobs_path() -> Path:
    return config.config_dir() / "server" / "jobs.json"


class JobStore:
    def __init__(self, path: Path | None = None):
        self.path = path or jobs_path()
        self._lock = threading.RLock()
        self.changed = threading.Condition()  # notified whenever a job changes (the scheduler waits on it)
        self.listeners: list[Callable[[Job], None]] = []  # told about every change (e.g. the phone's copy)
        self._jobs: dict[str, Job] = {}
        self._load()

    # --- persistence ------------------------------------------------------------------------------

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            items = json.loads(self.path.read_text())
        except ValueError:
            return
        for item in items if isinstance(items, list) else []:
            try:
                job = Job.from_json(item)
            except TypeError:
                continue
            if job.status == ASSIGNED:  # handed out but never confirmed before the restart: hand it out again
                job.status, job.assigned_to, job.assigned_name = QUEUED, "", ""
            self._jobs[job.id] = job

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump([j.to_json() for j in self._jobs.values()], f, indent=1)
        os.replace(tmp, self.path)

    def _changed(self, job: Job) -> None:
        self._prune()
        self._save()
        with self.changed:
            self.changed.notify_all()
        for listener in list(self.listeners):
            try:
                listener(job)
            except Exception:  # noqa: BLE001 - a listener must not break the store
                pass

    def _prune(self) -> None:
        finished = sorted((j for j in self._jobs.values() if j.status in FINISHED), key=lambda j: j.finished_at)
        for job in finished[: max(0, len(finished) - MAX_FINISHED)]:
            del self._jobs[job.id]

    # --- reading ----------------------------------------------------------------------------------

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None and len(job_id) >= 3:  # a unique prefix is enough, like git
                matches = [j for k, j in self._jobs.items() if k.startswith(job_id)]
                job = matches[0] if len(matches) == 1 else None
            return Job.from_json(job.to_json()) if job else None

    def list(self, limit: int = 50) -> list[Job]:
        """Active jobs first (oldest first), then finished ones (newest first)."""
        with self._lock:
            jobs = [Job.from_json(j.to_json()) for j in self._jobs.values()]
        active = sorted((j for j in jobs if j.status in ACTIVE), key=lambda j: (j.run_at or j.created_at, j.created_at))
        done = sorted((j for j in jobs if j.status in FINISHED), key=lambda j: j.finished_at, reverse=True)
        return (active + done)[:limit]

    def due(self, now: float | None = None) -> list[Job]:
        now = time.time() if now is None else now
        with self._lock:
            return sorted((Job.from_json(j.to_json()) for j in self._jobs.values() if j.due(now)),
                          key=lambda j: (j.run_at, j.created_at))

    def next_run_at(self) -> float | None:
        with self._lock:
            times = [j.run_at for j in self._jobs.values() if j.status == QUEUED]
        return min(times) if times else None

    def on_laptop(self, key_id: str, statuses: Iterable[str] = (ASSIGNED, RUNNING)) -> list[Job]:
        with self._lock:
            return [Job.from_json(j.to_json()) for j in self._jobs.values()
                    if j.assigned_to == key_id and j.status in tuple(statuses)]

    # --- changing ---------------------------------------------------------------------------------

    def add(self, job: Job) -> Job:
        with self._lock:
            self._jobs[job.id] = job
            self._changed(job)
            return Job.from_json(job.to_json())

    def update(self, job_id: str, *, when: Iterable[str] | None = None, **fields: Any) -> Job | None:
        """Sets fields on a job; only if its status is one of `when` (if given). The updated job, or None."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or (when is not None and job.status not in tuple(when)):
                return None
            for name, value in fields.items():
                setattr(job, name, value)
            if job.status in FINISHED and not job.finished_at:
                job.finished_at = time.time()
            self._changed(job)
            return Job.from_json(job.to_json())
