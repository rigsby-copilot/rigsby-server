"""Runs on the server: one at a time (there is one phone), each on its own thread.

A laptop starts a run with `run.start`; the run's progress and questions go to the laptops through
RemoteUI, and `run.finished` carries the final task. Finished runs are remembered briefly so a laptop
that was disconnected at the end can still collect the result with `run.status`.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable

from rigsby_server.connectors.atlas import Atlas
from rigsby_server.connectors.github import GitHub
from rigsby_server.agent.orchestrator import Orchestrator
from rigsby_server.connectors.slack import SlackConnector
from rigsby_core.channel import RemoteError
from rigsby_core.phone import Phone
from rigsby_core.models.task import Task, TaskStatus
from rigsby_server import devices
from rigsby_server.activity import Activity, LoggedPhone
from rigsby_server.memory import DeviceMemory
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


def default_orchestrator(phone: Phone | None, ui: RemoteUI, cancel: threading.Event, *, model: str | None,
                         max_steps: int, memory=None) -> Orchestrator:
    from rigsby_server.agent.claude import ClaudeCLI

    return Orchestrator(phone, ClaudeCLI(model=model), ui, max_steps=max_steps, cancel_event=cancel,
                        slack=SlackConnector.from_config(), github=GitHub.from_config(),
                        atlas=Atlas.from_config(), memory=memory)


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
                      origin_peer=run.origin_peer)
        self.activity.run_started()
        try:
            phone = Phone(LoggedPhone(self.phone_link, self.activity, "Rigsby")) if devices.phone() is not None else None
            orchestrator = self.make_orchestrator(phone, ui, run.cancel, model=params.get("model") or self.model,
                                                  max_steps=int(params.get("max_steps") or self.max_steps),
                                                  memory=DeviceMemory(self.laptops, run.origin, self.sync))
            task = orchestrator.run(run.objective, spoken=bool(params.get("spoken")),
                                    selected_text=params.get("selected_text"), source=params.get("source") or "cli",
                                    previous=params.get("previous"))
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
