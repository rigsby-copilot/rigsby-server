"""Run history as the server serves it to laptops (runs.list/get/screenshot)."""
import json

from rigsby_core import config
from rigsby_server import history


def make_run(run_id, objective, status="completed"):
    d = config.runs_dir() / run_id
    d.mkdir(parents=True)
    (d / "task.json").write_text(json.dumps({
        "objective": objective, "status": status, "summary": "ok", "steps": [], "notes": [],
        "started_at": 1, "finished_at": 2, "source": "voice",
    }))
    (d / "step_01.png").write_bytes(b"\x89PNG fake")
    return d


def test_runs_newest_first_with_screenshots():
    make_run("20260101-090000", "older")
    make_run("20260102-090000", "newer")
    assert [r["objective"] for r in history.list_runs()] == ["newer", "older"]
    assert history.read_run("20260102-090000")["screenshots"] == ["step_01.png"]
    assert history.screenshot("20260102-090000", "step_01.png").startswith(b"\x89PNG")


def test_paths_outside_the_run_logs_are_refused():
    make_run("20260102-090000", "x")
    assert history.read_run("../../etc") is None
    assert history.screenshot("20260102-090000", "task.json") is None
    assert history.screenshot("20260102-090000", "../step_01.png") is None
