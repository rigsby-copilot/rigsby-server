"""Task context: the task record and what the model needs to know about earlier steps.

Nothing is written to disk: the server only relays. The run's screenshots are kept in memory while it
runs, then handed to the profile's laptops with the task (run_relay.py) and dropped."""

from __future__ import annotations

import time

from rigsby_core.models.observation import DeviceInfo
from rigsby_core.models.task import Step, Task

HISTORY_WINDOW = 15


class TaskContext:
    def __init__(self, task: Task, device: DeviceInfo | None):
        self.task = task
        self.device = device
        self.run_id = time.strftime("%Y%m%d-%H%M%S")  # the run's name in the laptops' history
        self.screenshots: dict[str, bytes] = {}       # step_NN.png -> PNG, in memory only

    @property
    def device_line(self) -> str:
        d = self.device
        if d is None:
            return "(not connected yet)"
        return f"{d.manufacturer} {d.model}, Android {d.android_version}, {d.width}x{d.height}px"

    def add_step(self, step: Step) -> None:
        self.task.steps.append(step)

    def note(self, text: str) -> None:
        self.task.notes.append(f"(before step {len(self.task.steps) + 1}) {text}")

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

    def save_screenshot(self, step_index: int, png: bytes) -> str:
        name = f"step_{step_index:02d}.png"
        self.screenshots[name] = png
        return name
