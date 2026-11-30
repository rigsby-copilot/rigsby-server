"""The server relays run history between laptops and keeps none of it (run_relay.py)."""
import json
import threading
import time

from rigsby_core import crypto
from rigsby_core.channel import RemoteError
from rigsby_server.agent.context import TaskContext
from rigsby_server.run_relay import RunRelay
from rigsby_core.models.task import Task


class Laptop:
    """A laptop's run history, as run_history.py keeps it."""

    def __init__(self, runs=None, old=False):
        self.runs = runs or {}  # id -> {"task": ..., "shots": {name: bytes}}
        self.old = old

    def handle(self, method, p):
        if self.old:
            raise RemoteError("unknown", method)
        if method == "runs.store":
            self.runs.setdefault(p["id"], {"shots": {}})["task"] = p["task"]
        elif method == "runs.shot":
            self.runs[p["id"]]["shots"][p["name"]] = crypto.unb64(p["data_b64"])
        elif method == "runs.index":
            return {"ids": sorted(self.runs, reverse=True)}
        elif method == "runs.fetch":
            run = self.runs.get(p["id"])
            return {"task": run["task"], "shots": sorted(run["shots"])} if run else None
        elif method == "runs.fetch_shot":
            return {"data_b64": crypto.b64(self.runs[p["id"]]["shots"][p["name"]])}
        return {}


class Laptops:
    def __init__(self, **laptops):
        self.laptops = laptops

    def connected(self):
        return list(self.laptops)

    def request(self, key_id, method, params=None, timeout=30.0):
        return self.laptops[key_id].handle(method, params or {})


def settle(relay):
    time.sleep(0.05)
    with relay._lock:
        pass
    deadline = time.monotonic() + 5
    while any(t.name.startswith("rigsby-run-") for t in threading.enumerate()) and time.monotonic() < deadline:
        time.sleep(0.02)


def test_a_finished_run_goes_to_every_connected_laptop():
    a, b, old = Laptop(), Laptop(), Laptop(old=True)
    relay = RunRelay(Laptops(a=a, b=b, old=old))
    relay.deliver("20261129-101010", {"objective": "x"}, {"step_01.png": b"\x89PNG1"})
    settle(relay)
    for lap in (a, b):
        assert lap.runs["20261129-101010"] == {"task": {"objective": "x"}, "shots": {"step_01.png": b"\x89PNG1"}}


def test_a_laptop_that_was_offline_catches_up_both_ways():
    a = Laptop({"20261101-090000": {"task": {"objective": "a's"}, "shots": {"step_01.png": b"A"}}})
    b = Laptop({"20261102-090000": {"task": {"objective": "b's"}, "shots": {}}})
    relay = RunRelay(Laptops(a=a, b=b))
    assert relay.sync("b") == {"started": True}
    settle(relay)
    assert set(a.runs) == set(b.runs) == {"20261101-090000", "20261102-090000"}
    assert b.runs["20261101-090000"]["shots"] == {"step_01.png": b"A"}


def test_old_server_runs_are_handed_to_a_laptop_then_deleted(tmp_path):
    d = tmp_path / "20251101-090000"
    d.mkdir()
    (d / "task.json").write_text(json.dumps({"objective": "old"}))
    (d / "step_01.png").write_bytes(b"P")
    (tmp_path / "profiles").mkdir()  # other profiles' folders are left alone
    old, a = Laptop(old=True), Laptop()
    RunRelay(Laptops(old=old), legacy_root=lambda: tmp_path)._sync("old")
    assert d.exists()  # an older laptop can't take it: kept for the next one
    RunRelay(Laptops(a=a), legacy_root=lambda: tmp_path)._sync("a")
    assert a.runs["20251101-090000"] == {"task": {"objective": "old"}, "shots": {"step_01.png": b"P"}}
    assert not d.exists() and (tmp_path / "profiles").exists()


def test_the_task_context_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("RIGSBY_HOME", str(tmp_path))
    ctx = TaskContext(Task(objective="x", max_steps=1), None)
    assert ctx.save_screenshot(1, b"png") == "step_01.png" and ctx.screenshots == {"step_01.png": b"png"}
    assert not any(tmp_path.rglob("*"))


def test_pattern_approvals_ask_the_laptop_for_a_fingerprint():
    from rigsby_server.laptops import RemoteUI

    asked = []

    class Asker:
        def ask(self, origin, method, params, timeout, cancel, prefer_peer=None, problems=None):
            asked.append(params)
            return {"approved": True}

    ui = RemoteUI(Asker(), "run1", "laptop1", threading.Event())
    assert ui.confirm("unlock", ["locked"], biometric=True)
    assert ui.confirm("send it", ["sends a message"])
    assert asked[0]["biometric"] is True and "biometric" not in asked[1]
