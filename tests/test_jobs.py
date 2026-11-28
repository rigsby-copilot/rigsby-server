"""Claude Code jobs: the server's store (and, further down, the scheduler and the laptop runner)."""

import os
import stat

from rigsby_core.models.job import ASSIGNED, CANCELLED, DONE, QUEUED, RUNNING, Job, summary, tail
from rigsby_server import jobs as jobs_module
from rigsby_server.jobs import JobStore


def test_jobs_survive_a_restart_and_assigned_ones_go_back_to_the_queue():
    store = JobStore()
    a = store.add(Job.new("fix the flaky test", created_by="phone"))
    b = store.add(Job.new("write the changelog"))
    store.update(a.id, status=ASSIGNED, assigned_to="lap1")
    store.update(b.id, status=RUNNING, assigned_to="lap1")
    again = JobStore()
    assert again.get(a.id).status == QUEUED and again.get(a.id).assigned_to == ""
    assert again.get(b.id).status == RUNNING  # the laptop may still be running it; it says so when it reconnects
    assert stat.S_IMODE(os.stat(jobs_module.jobs_path()).st_mode) == 0o600


def test_due_respects_run_at_and_update_respects_when():
    store = JobStore()
    now = store.add(Job.new("now"))
    later = store.add(Job.new("later", run_at=10_000_000_000))
    assert [j.id for j in store.due()] == [now.id]
    assert store.next_run_at() == 0.0
    assert store.update(later.id, when=(RUNNING,), status=DONE) is None
    done = store.update(later.id, when=(QUEUED,), status=CANCELLED)
    assert done.status == CANCELLED and done.finished_at > 0


def test_lookup_by_prefix_and_listing_order():
    store = JobStore()
    a = store.add(Job.new("first"))
    b = store.add(Job.new("second"))
    store.update(a.id, status=DONE)
    assert store.get(b.id[:4]).id == b.id
    assert [j.id for j in store.list()] == [b.id, a.id]  # active first


def test_finished_jobs_are_pruned(monkeypatch):
    monkeypatch.setattr(jobs_module, "MAX_FINISHED", 2)
    store = JobStore()
    ids = [store.add(Job.new(f"job {i}")).id for i in range(4)]
    for i in ids:
        store.update(i, status=DONE)
    assert len(store.list()) == 2


def test_summary_and_tail():
    assert summary(Job.new("fix\n  the   bug")) == "fix the bug"
    assert summary({"prompt": "x" * 100}, 10) == "x" * 9 + "…"
    assert tail("abcdef", 4) == "…def"
