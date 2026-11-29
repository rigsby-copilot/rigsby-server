"""A laptop showing questions from a run started on another device (ElsewhereUI): Stop really stops
that run, and the panel clears when it ends instead of staying on "Stopping…"."""

import threading

from rigsby_core.models.task import Task, TaskStatus
from rigsby_client.voice.ui import ElsewhereUI
from tests.test_server import home, laptop, start_server, wait_for  # noqa: F401


class Surface:
    def __init__(self, press=None):
        self.shown: list[tuple[str, str, float | None]] = []
        self.press = press  # a button label to press when it appears

    def show(self, title, body="", *, tone="info", buttons=None, hide_after=None):
        self.shown.append((title, body, hide_after))
        for b in buttons or []:
            if b.label == self.press:
                threading.Thread(target=b.action, daemon=True).start()

    def hide(self):
        self.shown.append(("(hidden)", "", None))

    def set_title(self, title):
        pass


def test_stop_cancels_that_run_and_the_end_clears_the_panel():
    cancelled = []
    surface = Surface()
    ui = ElsewhereUI(surface, cancelled.append, log=lambda *_: None)
    ui.begin("run1")
    ui.stop()
    assert wait_for(lambda: cancelled == ["run1"])
    assert surface.shown[-1][0] == "Stopping…" and surface.shown[-1][2]   # hides by itself if no end comes
    ui.finished("other", "cancelled", "")                                 # another run: not ours
    assert surface.shown[-1][0] == "Stopping…"
    ui.finished("run1", "cancelled", "Stopped by you")
    assert surface.shown[-1][:2] == ("Stopped", "Stopped by you") and ui.run_id is None


def test_stopping_one_run_does_not_decline_the_next_runs_questions():
    ui = ElsewhereUI(Surface(), lambda run_id: None, log=lambda *_: None)
    ui.begin("run1")
    ui.stop()
    ui.begin("run2")
    assert not ui.cancel_event.is_set()


class AskingAgent:
    def __init__(self, ui, cancel):
        self.ui, self.cancel = ui, cancel

    def run(self, objective, **kwargs):
        task = Task(objective=objective, max_steps=5)
        self.ui.ask("Which account?")
        while not self.cancel.wait(0.05):   # works until stopped
            pass
        task.finish(TaskStatus.CANCELLED, "Stopped by you")
        return task


def test_end_to_end_stop_from_a_laptop_that_did_not_start_the_run(home):  # noqa: F811
    server = start_server(make_orchestrator=lambda phone, ui, cancel, **kw: AskingAgent(ui, cancel))
    link = laptop(server)
    surface = Surface(press="Stop")
    link.fallback_ui = ElsewhereUI(surface, lambda run_id: link.request("run.cancel", {"run_id": run_id}, timeout=15),
                                   log=lambda *_: None)
    started = server.runs.start({"objective": "something long"}, None)   # started elsewhere, e.g. the phone
    assert wait_for(lambda: server.runs.current() is None, timeout=10)  # Stop on this laptop ended it
    assert wait_for(lambda: surface.shown and surface.shown[-1][0] == "Stopped", timeout=5)
    assert server.runs.status(started["run_id"])["task"]["status"] == "cancelled"
    link.close(); server.stop()
