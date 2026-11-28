"""Translates validated actions into phone operations. Coordinates come in image space
and leave in device pixels."""

from __future__ import annotations

import time

from rigsby_core.connection import CommandError
from rigsby_core.phone import Phone
from rigsby_core.models.action import Action
from rigsby_core.models.observation import Observation
from rigsby_core.apps import AppCatalog  # noqa: F401 (re-exported)
from rigsby_core.models.task import StepResult


class Executor:
    def __init__(self, phone: Phone, apps: AppCatalog | None = None):
        self.phone = phone
        self.apps = apps or AppCatalog(phone)

    def execute(self, action: Action, obs: Observation) -> StepResult:
        try:
            return self._execute(action, obs)
        except CommandError as e:
            if e.code == "not_found":
                return StepResult(False, f"the Rigsby app on the phone is out of date and cannot do {action.type}; "
                                         "tell the user to install the latest Rigsby app on the phone. Do not imitate "
                                         "it with other actions.")
            return StepResult(False, f"phone reported {e.code}: {e.message}")

    def _execute(self, action: Action, obs: Observation) -> StepResult:
        t = action.type
        if t in ("tap", "long_press"):
            x, y = obs.to_device(action["x"], action["y"])
            self.phone.tap(x, y, duration_ms=700 if t == "long_press" else None)
            return StepResult(True, "")
        if t == "tap_element":
            element = obs.tree.get(action["element"]) if obs.tree else None
            if element is None:
                return StepResult(False, f"element [{action['element']}] is not on the current screen")
            self.phone.tap(*element.center)
            return StepResult(True, f"tapped '{element.label[:60]}'" if element.label else "")
        if t == "double_tap":
            if "element" in action.params:
                element = obs.tree.get(action["element"]) if obs.tree else None
                if element is None:
                    return StepResult(False, f"element [{action['element']}] is not on the current screen")
                self.phone.double_tap(*element.center)
                return StepResult(True, f"double-tapped '{element.label[:60]}'" if element.label else "")
            self.phone.double_tap(*obs.to_device(action["x"], action["y"]))
            return StepResult(True, "")
        if t == "lock_phone":
            self.phone.lock()
            return StepResult(True, "the phone is locked")
        if t == "swipe":
            x1, y1 = obs.to_device(action["x"], action["y"])
            x2, y2 = obs.to_device(action["x2"], action["y2"])
            self.phone.swipe(x1, y1, x2, y2, action.get("duration_ms", 400))
            return StepResult(True, "")
        if t == "scroll":
            return self._scroll(action, obs)
        if t == "type_text":
            self.phone.type_text(action["text"], submit=action.get("submit", False))
            return StepResult(True, "")
        if t == "back":
            self.phone.back()
            return StepResult(True, "")
        if t == "home":
            self.phone.home()
            return StepResult(True, "")
        if t == "launch_app":
            package, message = self.apps.resolve(action["app"])
            if package is None:
                return StepResult(False, message)
            self.phone.launch_app(package)
            return StepResult(True, f"launched {message} ({package})")
        if t == "wait":
            time.sleep(action["seconds"])
            return StepResult(True, "")
        return StepResult(False, f"action {t} cannot be executed on the phone")

    def _scroll(self, action: Action, obs: Observation) -> StepResult:
        if "element" in action.params:
            element = obs.tree.get(action["element"]) if obs.tree else None
            if element is None:
                return StepResult(False, f"element [{action['element']}] is not on the current screen")
            left, top, right, bottom = element.bounds
        else:
            # Middle band of the screen: avoids status bar, nav bar and edge-swipe gestures.
            left, right = int(obs.device_width * 0.1), int(obs.device_width * 0.9)
            top, bottom = int(obs.device_height * 0.2), int(obs.device_height * 0.8)
        cx, cy = (left + right) // 2, (top + bottom) // 2
        dx, dy = int((right - left) * 0.3), int((bottom - top) * 0.3)
        # "down" means reveal content further down, so the finger moves up.
        start, end = {
            "down": ((cx, cy + dy), (cx, cy - dy)),
            "up": ((cx, cy - dy), (cx, cy + dy)),
            "right": ((cx + dx, cy), (cx - dx, cy)),
            "left": ((cx - dx, cy), (cx + dx, cy)),
        }[action["direction"]]
        self.phone.swipe(*start, *end, duration_ms=450)
        return StepResult(True, "")
