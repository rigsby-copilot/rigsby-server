"""Run history and memory, as plain data. Lives with the agent; laptops read it through the server
(runs.list, runs.get, runs.screenshot, memory.get, memory.put), e.g. for the portal."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from rigsby_core import config
from rigsby_server import memory

RUN_ID = re.compile(r"^\d{8}-\d{6}$")
SHOT = re.compile(r"^step_\d{2,}\.png$")
MAX_RUNS = 300


class MemoryConflict(Exception):
    """The memory file changed since the editor loaded it."""


def list_runs(limit: int = MAX_RUNS) -> list[dict[str, Any]]:
    root = config.runs_dir()
    if not root.exists():
        return []
    runs = []
    for d in sorted((p for p in root.iterdir() if RUN_ID.match(p.name)), reverse=True)[:limit]:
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


def read_run(run_id: str) -> dict[str, Any] | None:
    if not RUN_ID.match(run_id):
        return None
    d = config.runs_dir() / run_id
    task = _read_task(d)
    if task is None:
        return None
    task["id"] = run_id
    task["screenshots"] = sorted(p.name for p in d.glob("step_*.png"))
    return task


def screenshot(run_id: str, name: str) -> bytes | None:
    if not (RUN_ID.match(run_id) and SHOT.match(name)):
        return None
    f = config.runs_dir() / run_id / name
    return f.read_bytes() if f.is_file() else None


def memory_json() -> dict[str, Any]:
    return {"text": memory.read(), "path": str(memory.path())}


def write_memory(text: str, base: str | None = None) -> dict[str, Any]:
    """`base` is the text the editor started from: refuse (MemoryConflict) if a note was added
    meanwhile, e.g. "remember …" by voice."""
    if base is not None and base != memory.read():
        raise MemoryConflict("Memory changed while you were editing.")
    memory.write(text)
    return memory_json()


def _read_task(d: Path) -> dict[str, Any] | None:
    try:
        return json.loads((d / "task.json").read_text())
    except (OSError, ValueError):
        return None
