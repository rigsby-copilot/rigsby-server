"""Test doubles: an in-memory phone and a scripted reasoner."""

from __future__ import annotations

import io

from PIL import Image

from rigsby_core.connection import CommandError
from rigsby_core.models.observation import DeviceInfo, Screenshot, UiTree


def png(width: int, height: int) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), (255, 255, 255)).save(out, format="PNG")
    return out.getvalue()


def tree(*nodes: dict) -> UiTree:
    return UiTree.from_json({"package": "com.example.shop", "nodes": list(nodes)})


class FakePhone:
    def __init__(self, width: int = 1080, height: int = 2400, trees: list[UiTree] | None = None, secure: bool = False,
                 locked_polls: int = 0, pattern_saved: bool = False, unlock_works: bool = True,
                 app_prompt: str | None = None, app_prompt_allowed: bool = False):
        self.width, self.height = width, height
        self.trees = trees or [tree()]
        self.secure = secure
        self.calls: list[tuple] = []
        self.screenshots = 0
        # The phone reports "locked" for this many lock_state calls, unless unlocked first.
        self.locked_polls = locked_polls
        self.pattern_saved = pattern_saved
        self.unlock_works = unlock_works
        self.tree_reads = 0
        self.app_prompt = app_prompt
        self.app_prompt_allowed = app_prompt_allowed
        self.apps = [
            {"label": "Blinkit", "package": "com.grofers.customerapp"},
            {"label": "Google Authenticator", "package": "com.google.android.apps.authenticator2"},
            {"label": "Microsoft Authenticator", "package": "com.azure.authenticator"},
        ]

    def device_info(self) -> DeviceInfo:
        return DeviceInfo.from_json(
            {"manufacturer": "Test", "model": "Phone", "android_version": "15", "sdk_int": 35,
             "screen": {"width": self.width, "height": self.height, "density_dpi": 420, "rotation": 0},
             "accessibility_connected": True, "screenshot_supported": True}
        )

    def screenshot(self) -> Screenshot:
        self.screenshots += 1
        if self.secure:
            raise CommandError("secure_window", "The current app blocks screenshots (secure window)")
        return Screenshot(png(self.width, self.height), self.width, self.height, 0)

    def ui_tree(self) -> UiTree:
        self.tree_reads += 1
        return self.trees[min(len(self.calls), len(self.trees) - 1)]

    def lock_state(self):
        locked = self.locked_polls > 0
        self.locked_polls = max(0, self.locked_polls - 1)
        return {"locked": locked, "secure": True, "screen_on": True,
                "pattern_saved": self.pattern_saved, "pattern_paused": False,
                "app_prompt": None if locked else self.app_prompt,
                "app_prompt_allowed": self.app_prompt_allowed}

    def unlock(self, target="lock_screen"):
        self.calls.append(("unlock",) if target == "lock_screen" else ("unlock", target))
        if not self.unlock_works:
            raise CommandError("unlock_failed", "still locked")
        if target == "app_prompt":
            self.app_prompt = None
        self.locked_polls = 0
        return {"unlocked": True}

    def list_apps(self):
        return self.apps

    def tap(self, x, y, duration_ms=None):
        self.calls.append(("tap", x, y))

    def double_tap(self, x, y):
        self.calls.append(("double_tap", x, y))

    def lock(self):
        self.calls.append(("lock",))
        self.locked_polls = 10_000  # stays locked until unlocked

    def swipe(self, x1, y1, x2, y2, duration_ms=400):
        self.calls.append(("swipe", x1, y1, x2, y2))

    def back(self):
        self.calls.append(("back",))

    def home(self):
        self.calls.append(("home",))

    def type_text(self, text, submit=False):
        self.calls.append(("type", text, submit))

    def launch_app(self, package):
        self.calls.append(("launch", package))


class ScriptedReasoner:
    def __init__(self, decisions: list[dict]):
        self.decisions = list(decisions)
        self.prompts: list[list[dict]] = []
        self.system_prompts: list[str] = []
        self.workdir = None

    def decide(self, system_prompt, content, schema):
        self.prompts.append(content)
        self.system_prompts.append(system_prompt)
        return self.decisions.pop(0)


class AutoUI:
    def __init__(self, approve: bool = True, answer: str = "ok"):
        self.approve = approve
        self.answer = answer
        self.confirmations: list[tuple[str, list[str]]] = []
        self.questions: list[str] = []

    def info(self, message): pass
    def decision(self, step, decision): pass
    def result(self, step): pass

    def confirm(self, action, reasons):
        self.confirmations.append((action, reasons))
        return self.approve

    def ask(self, question):
        self.questions.append(question)
        return self.answer
