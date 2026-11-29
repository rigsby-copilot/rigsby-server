"""Run history as plain data. Lives with the agent; laptops read it through the server
(runs.list, runs.get, runs.screenshot), e.g. for the portal. (The memory lives on the devices.)"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from rigsby_core import config

RUN_ID = re.compile(r"^\d{8}-\d{6}$")
SHOT = re.compile(r"^step_\d{2,}\.png$")
MAX_RUNS = 300


def _roots(roots: list[Path] | None) -> list[Path]:
    return roots if roots else [config.runs_dir()]


def _find(run_id: str, roots: list[Path] | None) -> Path | None:
    for root in _roots(roots):
        if (root / run_id).is_dir():
            return root / run_id
    return None


def list_runs(limit: int = MAX_RUNS, roots: list[Path] | None = None) -> list[dict[str, Any]]:
    """The runs in `roots` (a profile's folders; default: the runs folder), newest first."""
    found = [p for root in _roots(roots) if root.exists() for p in root.iterdir() if RUN_ID.match(p.name)]
    runs = []
    for d in sorted(found, key=lambda p: p.name, reverse=True)[:limit]:
        task = _read_task(d)
        if task is None:
            continue
        runs.append({
            "id": d.name,
            "objective": task.get("objective"),
            "status": task.get("status"),
            "summary": task.get("summary"),
            "source": task.get("source", "cli"),
            "selected_text": task.get("selected_text"),
            "started_at": task.get("started_at"),
            "finished_at": task.get("finished_at"),
            "step_count": len(task.get("steps") or []),
        })
    return runs


def read_run(run_id: str, roots: list[Path] | None = None) -> dict[str, Any] | None:
    if not RUN_ID.match(run_id):
        return None
    d = _find(run_id, roots)
    task = _read_task(d) if d is not None else None
    if task is None:
        return None
    task["id"] = run_id
    task["screenshots"] = sorted(p.name for p in d.glob("step_*.png"))
    return task


def screenshot(run_id: str, name: str, roots: list[Path] | None = None) -> bytes | None:
    if not (RUN_ID.match(run_id) and SHOT.match(name)):
        return None
    d = _find(run_id, roots)
    f = d / name if d is not None else None
    return f.read_bytes() if f is not None and f.is_file() else None


def _read_task(d: Path) -> dict[str, Any] | None:
    try:
        return json.loads((d / "task.json").read_text())
    except (OSError, ValueError):
        return None
