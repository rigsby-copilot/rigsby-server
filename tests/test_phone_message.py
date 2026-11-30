"""A WhatsApp message on the phone: the laptops are told, and an accepted prompt unlocks and shows it."""
import pytest

from rigsby_core.connection import CommandError
from rigsby_core.models.task import TaskStatus
from rigsby_server.agent.orchestrator import Orchestrator
from rigsby_server.profiles import ProfileHub
from rigsby_server.activity import Activity
from tests.fakes import AutoUI, FakePhone, ScriptedReasoner


class Phone(FakePhone):
    def __init__(self, error=None, **kw):
        super().__init__(**kw)
        self.conn, self.error = self, error

    def call(self, path, payload=None):
        if self.error:
            raise self.error
        self.calls.append((path,))


def show(phone, approve=True):
    ui = AutoUI(approve=approve)
    # No scripted decisions: asking the model would fail.
    return Orchestrator(phone, ScriptedReasoner([]), ui).run("Show my new WhatsApp message", source="phone_message"), ui


def test_unlocks_after_approval_then_opens_the_notifications():
    phone = Phone(locked_polls=5, pattern_saved=True)
    task, ui = show(phone)
    assert task.status == TaskStatus.COMPLETED
    assert phone.calls == [("unlock",), ("/input/notifications",)] and phone.tree_reads == phone.screenshots == 0
    assert ui.confirmations[0][0] == "unlock the phone's lock screen with your saved pattern"


def test_an_unlocked_phone_needs_no_approval():
    phone = Phone()
    task, ui = show(phone)
    assert task.status == TaskStatus.COMPLETED and ui.confirmations == [] and phone.calls == [("/input/notifications",)]


def test_declined_or_impossible_does_nothing():
    phone = Phone(locked_polls=5, pattern_saved=True)
    assert show(phone, approve=False)[0].status == TaskStatus.CANCELLED and phone.calls == []
    phone = Phone(locked_polls=5)
    task, ui = show(phone)
    assert task.status == TaskStatus.FAILED and "no unlock pattern" in task.summary and ui.confirmations == []


def test_a_failed_unlock_is_not_retried():
    phone = Phone(locked_polls=5, pattern_saved=True, unlock_works=False)
    assert show(phone)[0].status == TaskStatus.FAILED and phone.calls == [("unlock",)]


def test_an_older_phone_app_is_named():
    task, _ = show(Phone(error=CommandError("not_found", "Unknown path")))
    assert task.status == TaskStatus.FAILED and "0.3.5" in task.summary


def test_the_phones_nudge_reaches_the_laptops_without_content(monkeypatch):
    hub = ProfileHub("", activity=Activity(), model=None, max_steps=5, make_orchestrator=lambda *a, **k: None)
    sent = []
    monkeypatch.setattr(hub.laptops, "broadcast", lambda name, params: sent.append((name, params)))
    hub.phone_event("whatsapp_message")
    assert sent == [("phone.message", {"app": "WhatsApp"})]
