"""Runs on the server: one at a time per profile (it has one phone), each on its own thread.

A laptop starts a run with `run.start`; the run's progress and questions go to the laptops through
RemoteUI, and `run.finished` carries the final task. Finished runs are remembered briefly so a laptop
that was disconnected at the end can still collect the result with `run.status`.
"""

from __future__ import annotations

import functools
import re
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from rigsby_server.connectors.atlas import Atlas
from rigsby_server.connectors.github import GitHub
from rigsby_server.agent.orchestrator import Orchestrator
from rigsby_server.connectors.slack import SlackConnector
from rigsby_core.channel import ChannelClosed, RemoteError
from rigsby_core.phone import Phone
from rigsby_core.models.job import FINISHED, parse_past, summary
from rigsby_core.models.task import StepResult, Task, TaskStatus
from rigsby_server import devices
from rigsby_server.activity import Activity, LoggedPhone
from rigsby_server.memory import DeviceMemory
from rigsby_server.jobs import laptop_name
from rigsby_server.laptops import Laptops, RemoteUI
from rigsby_server.phone_link import PhoneLink

KEEP_FINISHED = 20


@dataclass
class Run:
    run_id: str
    objective: str
    origin: str | None
    origin_peer: Any = None  # the laptop connection that started it
    cancel: threading.Event = field(default_factory=threading.Event)
    task: Task | None = None
    started_at: float = field(default_factory=time.time)

    def status_json(self) -> dict[str, Any]:
        return {"run_id": self.run_id, "objective": self.objective,
                "state": "finished" if self.task is not None else "running",
                "task": self.task.to_json() if self.task is not None else None}


MAX_HISTORY = 20        # past jobs listed at once
HISTORY_RESULT = 500    # of each one's result (its end); one job is shown in full
NOT_FOR_OTHERS = "the user's past jobs are not available to a request from someone else in a room"
PHONE_ORIGIN = "phone"  # a run started by voice on the phone (no laptop connection behind it)


class RunJobs:
    """Claude Code jobs for one run's orchestrator, as step results (the relay in jobs.py does the work)."""

    def __init__(self, relay, origin: str | None, source: str = ""):
        self.relay = relay
        # Someone else's request: its summary goes back to the room, so the user's own Claude Code sessions stay out.
        self.hide_direct = source == "room_request"
        self.origin = origin or ""
        self.created_by = PHONE_ORIGIN if origin == PHONE_ORIGIN else (laptop_name(origin) if origin else "Rigsby")

    def create(self, prompt: str, folder: str, laptop: str = "", when: str = "", past: str = "") -> StepResult:
        if past and self.hide_direct:
            return StepResult(False, NOT_FOR_OTHERS)
        try:
            job = self.relay.create({"prompt": prompt, "folder": folder, "laptop": laptop, "when": when, "past": past},
                                    created_by=self.created_by, requester=self.origin)
        except RemoteError as e:
            return StepResult(False, f"no job was started: {e.message}")
        # The laptop read `when` in the user's time zone; the server's clock may be in another one.
        at = f" It is scheduled for {when}." if job.get("run_at") and when else ""
        if job.get("repeat"):
            at = f" It repeats {job['repeat']}, until it is cancelled."
        return StepResult(True, f"job {job['id']} handed to {job['laptop_name']}, in {job['folder']}.{at} "
                                "It runs there by itself; the user is told when it ends.")

    def list(self) -> StepResult:
        try:
            listing = self.relay.list()
        except RemoteError as e:
            return StepResult(False, e.message)
        lines = []
        for lap in listing.get("laptops") or []:
            lines.append(f"laptop {lap['name']}: " + ("takes jobs" if lap["available"] else f"no jobs ({lap['reason']})"))
        jobs = [j for j in listing.get("jobs") or [] if not (self.hide_direct and j.get("origin") == "direct")]
        for job in jobs[:15]:
            detail = job.get("progress") if job.get("status") == "running" else (job.get("error") or job.get("result") or "")
            detail = " ".join(str(detail).split())
            lines.append(f"job {job['id']} on {job['laptop_name']}: {job['status']}, “{summary(job, 70)}”"
                         + (f", repeats {job['repeat']}" if job.get("repeat") and job.get("status") not in FINISHED else "")
                         + (f" — {detail[:400]}" if detail else ""))
        if not jobs:
            lines.append("no jobs on the laptops online")
        return StepResult(True, "\n".join(lines))

    def history(self, query: str = "", job_id: str = "", past: str = "") -> StepResult:
        """Past jobs: those that match, shortly, or one in full. Ages, not clock times: the server's clock may be
        in another time zone than the user."""
        if self.hide_direct:
            return StepResult(False, NOT_FOR_OTHERS)
        try:
            hours = parse_past(past)
            jobs = self.relay.list().get("jobs") or []
        except ValueError as e:
            return StepResult(False, str(e))
        except RemoteError as e:
            return StepResult(False, e.message)
        if job_id:
            found = [j for j in jobs if str(j["id"]) == job_id] or [j for j in jobs if str(j["id"]).startswith(job_id)]
            if len(found) != 1:
                return StepResult(False, f"{'no' if not found else 'more than one'} job {job_id!r} on the laptops online")
            return StepResult(True, _job_in_full(found[0]))
        now = time.time()
        jobs = [j for j in jobs if j.get("status") in FINISHED
                and (not hours or float(j.get("finished_at") or 0) >= now - hours * 3600)]
        words = query.lower().split()
        if words:
            jobs = [j for j in jobs if all(w in _searchable(j) for w in words)]
        lines = [f"{len(jobs)} past jobs" + (f" matching {query!r}" if words else "")
                 + (f", newest {MAX_HISTORY} shown" if len(jobs) > MAX_HISTORY else "")]
        for j in jobs[:MAX_HISTORY]:
            outcome = " ".join(str(j.get("error") or j.get("result") or "").split())
            lines.append(f"job {j['id']} on {j.get('laptop_name')}, in {j.get('folder')}: {j['status']} {_ago(j, now)}, "
                         f"“{summary(j, 120)}”" + (f" — …{outcome[-HISTORY_RESULT:]}" if len(outcome) > HISTORY_RESULT
                                                  else f" — {outcome}" if outcome else ""))
        return StepResult(True, "\n".join(lines))

    def cancel(self, job_id: str) -> StepResult:
        try:
            job = self.relay.cancel({"id": job_id})
        except RemoteError as e:
            return StepResult(False, e.message)
        ended = "; it won't repeat any more" if job.get("repeat") and job.get("status") == "cancelled" else ""
        return StepResult(True, f"job {job['id']} on {job['laptop_name']}: {job['status']}{ended}")


def _searchable(job: dict[str, Any]) -> str:
    return " ".join(str(job.get(k) or "") for k in ("id", "title", "prompt", "result", "error", "folder", "laptop_name",
                                                    "status")).lower()


def _ago(job: dict[str, Any], now: float) -> str:
    minutes = max(0, int((now - float(job.get("finished_at") or now)) // 60))
    return f"{minutes}m ago" if minutes < 90 else f"{minutes // 60}h ago" if minutes < 48 * 60 else f"{minutes // 1440}d ago"


def _job_in_full(job: dict[str, Any]) -> str:
    lines = [f"job {job['id']} on {job.get('laptop_name')}, in {job.get('folder')}: {job.get('status')}"
             + (f" {_ago(job, time.time())}" if job.get("status") in FINISHED else "")
             + (f", repeats {job['repeat']}" if job.get("repeat") else "")
             + f", from {job.get('created_by') or '?'}", f"Asked: {str(job.get('prompt') or '')[:4000]}"]
    for label in ("progress", "error", "result"):
        if job.get(label):
            lines.append(f"{label.capitalize()}: {job[label]}")
    return "\n".join(lines)


KEYS_TIMEOUT_S = 10.0
CONNECTORS = ("slack", "github", "atlas")


def connector_keys(laptops: Laptops, origin: str | None) -> dict[str, Any]:
    """The profile's Slack, GitHub and Atlas keys, from its laptops (they are never stored here).

    The laptop that started the run is asked first, then the profile's other laptops, for whatever is
    still missing. A laptop that is busy, gone or too old to know `connectors.get` is skipped."""
    online = laptops.connected()
    order = ([origin] if origin in online else []) + [k for k in online if k != origin]
    keys: dict[str, Any] = {}
    for key_id in order:
        try:
            got = laptops.request(key_id, "connectors.get", {}, timeout=KEYS_TIMEOUT_S)
        except (RemoteError, ChannelClosed, TimeoutError):
            continue
        if isinstance(got, dict):
            for name in CONNECTORS:
                if name not in keys and isinstance(got.get(name), dict) and got[name]:
                    keys[name] = got[name]
        if len(keys) == len(CONNECTORS):
            break
    return keys


@functools.lru_cache(maxsize=1)
def neutral_dir() -> Path:
    """An empty folder for the claude CLI to run in: no CLAUDE.md, and no one's name in its path."""
    return Path(tempfile.mkdtemp(prefix="rigsby-claude-"))


def user_label(email: str, name: str) -> str:
    """Who a run is for, as the prompt says it: one line, whatever a laptop sent."""
    name = re.sub(r"[^\w .'-]", "", " ".join(name.split()))[:40].strip()
    return f"{name} <{email}>" if name and email else name or email


def default_orchestrator(phone: Phone | None, ui: RemoteUI, cancel: threading.Event, *, model: str | None,
                         max_steps: int, memory=None, jobs=None,
                         keys: dict[str, Any] | None = None, user: str = "") -> Orchestrator:
    """`keys`: the profile's own connector keys for this run (connector_keys), kept only in memory."""
    from rigsby_server.agent.claude import ClaudeCLI

    keys = keys or {}
    return Orchestrator(phone, ClaudeCLI(model=model, workdir=neutral_dir()), ui, user=user, max_steps=max_steps, cancel_event=cancel,
                        slack=SlackConnector.from_keys(keys.get("slack")),
                        github=GitHub.from_keys(keys.get("github")),
                        atlas=Atlas.from_keys(keys.get("atlas")), memory=memory, jobs=jobs)


class Runs:
    def __init__(self, phone_link: PhoneLink, laptops: Laptops, *, model: str | None = None, max_steps: int = 25,
                 make_orchestrator: Callable[..., Orchestrator] = default_orchestrator,
                 activity: Activity | None = None, sync=None):
        self.phone_link = phone_link
        self.laptops = laptops
        self.model = model
        self.max_steps = max_steps
        self.make_orchestrator = make_orchestrator
        self.activity = activity or Activity()
        self.sync = sync
        self.jobs = None  # the JobRelay (jobs.py), set by the server: runs may hand work to Claude Code
        self.phone_asker = None  # phone_voice.PhoneAsker: a run started on the phone asks there
        self.on_finished: Callable[[Run], None] | None = None  # e.g. tell the phone how its voice command ended
        self.email = ""            # the profile (profiles.py): its phone
        self.relay = None          # run_relay.RunRelay: hands each finished run to the laptops (nothing kept here)
        self.memory_extra = None   # adds to what a run reads from memory (rooms: the rooms' notes)
        self._lock = threading.Lock()
        self._current: Run | None = None
        self._finished: OrderedDict[str, Run] = OrderedDict()

    def current(self) -> Run | None:
        return self._current

    def start(self, params: dict[str, Any], origin: str | None, origin_peer: Any = None) -> dict[str, Any]:
        objective = str(params.get("objective") or "").strip()
        if not objective:
            raise RemoteError("invalid", "The objective is empty.")
        with self._lock:
            if self._current is not None:
                raise RemoteError("busy", f"Rigsby is already working on “{self._current.objective}”.")
            run = Run(uuid.uuid4().hex[:12], objective, origin, origin_peer)
            self._current = run
        threading.Thread(target=self._run, args=(run, params), name=f"rigsby-run-{run.run_id}", daemon=True).start()
        return {"run_id": run.run_id}

    def cancel(self, run_id: str) -> dict[str, Any]:
        run = self._current
        if run is None or run.run_id != run_id:
            return {"cancelled": False}
        run.cancel.set()
        return {"cancelled": True}

    def status(self, run_id: str) -> dict[str, Any]:
        run = self._current if self._current is not None and self._current.run_id == run_id else None
        run = run or self._finished.get(run_id)
        if run is None:
            raise RemoteError("not_found", "No such run (it may have finished long ago).")
        return run.status_json()

    def _run(self, run: Run, params: dict[str, Any]) -> None:
        ui = RemoteUI(self.laptops, run.run_id, run.origin, run.cancel, activity=self.activity,
                      origin_peer=run.origin_peer,
                      phone_asker=self.phone_asker if run.origin == PHONE_ORIGIN else None)
        self.activity.run_started()
        try:
            phone = Phone(LoggedPhone(self.phone_link, self.activity, "Rigsby")) if devices.phone(self.email) is not None else None
            extra = {"jobs": RunJobs(self.jobs, run.origin, str(params.get("source") or ""))} if self.jobs is not None else {}
            keys = connector_keys(self.laptops, None if run.origin == PHONE_ORIGIN else run.origin)
            if keys:
                extra["keys"] = keys
            if user := user_label(self.email, str(params.get("user_name") or "")):
                extra["user"] = user
            orchestrator = self.make_orchestrator(phone, ui, run.cancel, model=params.get("model") or self.model,
                                                  max_steps=int(params.get("max_steps") or self.max_steps),
                                                  memory=DeviceMemory(self.laptops, run.origin, self.sync), **extra)
            task = orchestrator.run(run.objective, spoken=bool(params.get("spoken")),
                                    selected_text=params.get("selected_text"), source=params.get("source") or "cli",
                                    previous=params.get("previous"))
            ctx = getattr(orchestrator, "last_context", None)
            if ctx is not None and self.relay is not None:
                self.relay.deliver(ctx.run_id, task.to_json(), ctx.screenshots)
        except Exception as e:  # noqa: BLE001 - always report an end to the laptop
            task = Task(objective=run.objective, max_steps=self.max_steps)
            task.finish(TaskStatus.FAILED, f"Rigsby hit an error: {type(e).__name__}: {e}")
        run.task = task
        self.activity.run_finished(task.status.value, len(task.steps), time.time() - run.started_at)
        with self._lock:
            self._current = None
            self._finished[run.run_id] = run
            while len(self._finished) > KEEP_FINISHED:
                self._finished.popitem(last=False)
        self.laptops.broadcast("run.finished", {"run_id": run.run_id, "task": task.to_json()})
        if self.on_finished is not None:
            try:
                self.on_finished(run)
            except Exception:  # noqa: BLE001
                pass
