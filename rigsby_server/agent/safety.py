"""Laptop-side guards that do not depend on the model's judgement.

The model is asked to flag irreversible actions itself; these checks are a second,
independent net that forces confirmation based on what is actually on the screen.
They are generic (no per-app rules).
"""

from __future__ import annotations

import re

from rigsby_core.models.action import Action
from rigsby_core.models.observation import Observation, UiElement

# Labels of controls that commonly commit money, messages or data.
_COMMIT_WORDS = re.compile(
    r"\b("
    r"pay|pay now|place order|confirm order|order now|buy|buy now|purchase|checkout and pay|"
    r"send|send money|transfer|post|publish|tweet|"
    r"delete|remove account|uninstall|erase|factory reset|"
    r"subscribe|book now|confirm booking|confirm payment|proceed to pay|slide to pay|swipe to pay|"
    r"approve|submit"
    r")\b",
    re.IGNORECASE,
)


def target_element(action: Action, obs: Observation) -> UiElement | None:
    if obs.tree is None:
        return None
    if action.type == "tap_element" or (action.type == "double_tap" and "element" in action.params):
        return obs.tree.get(action["element"])
    if action.type in ("tap", "long_press", "double_tap"):
        return obs.tree.element_at(*obs.to_device(action["x"], action["y"]))
    return None


def confirmation_reason(action: Action, obs: Observation) -> str | None:
    """Why this action needs the user's approval regardless of what the model said, or None."""
    if action.type == "type_text" and action.get("submit"):
        focused = obs.tree.focused_input() if obs.tree else None
        label = focused.label if focused else ""
        if label and _COMMIT_WORDS.search(label):
            return f"submits the field '{label}'"
    element = target_element(action, obs)
    if element is not None:
        label = element.label
        if label and _COMMIT_WORDS.search(label):
            return f"taps '{label[:80]}'"
    return None


def blocked_reason(action: Action, obs: Observation) -> str | None:
    """Actions Rigsby refuses outright."""
    if action.type == "type_text" and obs.tree is not None:
        focused = obs.tree.focused_input()
        if focused is not None and focused.password:
            return "Rigsby never types into password or PIN fields; ask the user to do it."
    return None
