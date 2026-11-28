"""Task context: the task record, what the model needs to know about earlier steps,
and the on-disk run log (screenshots + task.json) for every run."""

from __future__ import annotations

import json
import time
from pathlib import Path

from rigsby_core.config import runs_dir
from rigsby_core.models.observation import DeviceInfo
from rigsby_core.models.task import Step, Task

HISTORY_WINDOW = 15


class TaskContext:
    def __init__(self, task: Task, device: DeviceInfo | None, run_root: Path | None = None):
        self.task = task
        self.device = device
        self.run_dir = (run_root or runs_dir()) / time.strftime("%Y%m%d-%H%M%S")
        self.run_dir.mkdir(parents=True, exist_ok=True)

    @property
    def device_line(self) -> str:
        d = self.device
        if d is None:
            return "(not connected yet)"
        return f"{d.manufacturer} {d.model}, Android {d.android_version}, {d.width}x{d.height}px"

    def add_step(self, step: Step) -> None:
        self.task.steps.append(step)
        self.save()

    def note(self, text: str) -> None:
        self.task.notes.append(f"(before step {len(self.task.steps) + 1}) {text}")
        self.save()

    def render_history(self) -> str:
        steps = self.task.steps
        if not steps and not self.task.notes:
            return "(nothing yet: this is the first step)"
        lines = []
        hidden = max(0, len(steps) - HISTORY_WINDOW)
        if hidden:
            lines.append(f"({hidden} earlier steps omitted)")
        for step in steps[hidden:]:
            outcome = "pending" if step.result is None else ("OK" if step.result.ok else "FAILED")
            detail = f" - {step.result.message}" if step.result and step.result.message else ""
            lines.append(f"{step.index}. {step.action.describe()} -> {outcome}{detail}")
            if step.progress:
                lines.append(f"   intent: {step.progress}")
        if self.task.notes:
            lines.append("")
            lines.append("NOTES:")
            lines.extend(f"- {n}" for n in self.task.notes[-10:])
        return "\n".join(lines)

    def save_screenshot(self, step_index: int, png: bytes) -> Path:
        path = self.run_dir / f"step_{step_index:02d}.png"
        path.write_bytes(png)
        return path

    def save(self) -> None:
        (self.run_dir / "task.json").write_text(json.dumps(self.task.to_json(), indent=2))
