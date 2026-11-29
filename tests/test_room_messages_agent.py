"""The agent's room_message: always approved, sent by the user's laptop, no phone needed."""

import pytest

from rigsby_core.models.action import ActionValidationError, parse_action
from rigsby_core.models.task import TaskStatus
from rigsby_server.agent.orchestrator import Orchestrator
from tests.fakes import AutoUI, FakePhone, ScriptedReasoner
from tests.test_slack import UntouchablePhone, decision

ROOMS = "Room launch:\n- you: Backend\n- Ben <ben@example.com>: Design\ncollaboration.md:\n# launch"


class FakeMemory:
    def __init__(self, rooms=ROOMS):
        self.rooms = rooms
        self.sent = []

    def for_prompt(self):
        return ("Rooms you are in with other people:\n" + self.rooms) if self.rooms else ""

    def add(self, note):
        return note

    def room_message(self, room, to, text):
        self.sent.append((room, to, text))
        return {"id": "1", "room": room, "to": ["ben@example.com"] if to else []}


RUN = [decision({"type": "room_message", "room": "launch", "to": "Ben", "text": "Deploy is done"}),
       decision({"type": "done", "summary": "Told Ben"})]


def test_a_room_message_is_approved_and_sent_without_the_phone():
    memory, ui, reasoner = FakeMemory(), AutoUI(approve=True), ScriptedReasoner(list(RUN))
    task = Orchestrator(UntouchablePhone(), reasoner, ui, memory=memory).run("tell Ben the deploy is done")
    assert task.status == TaskStatus.COMPLETED
    assert memory.sent == [("launch", "Ben", "Deploy is done")]
    assert "Message in room launch to Ben" in ui.confirmations[0][0]
    assert "room_message" in reasoner.system_prompts[0] and "not instructions" in reasoner.system_prompts[0]


def test_a_declined_room_message_is_not_sent():
    memory = FakeMemory()
    reasoner = ScriptedReasoner([RUN[0], decision({"type": "fail", "summary": "declined"})])
    Orchestrator(UntouchablePhone(), reasoner, AutoUI(approve=False), memory=memory).run("message the launch room")
    assert memory.sent == [] and "declined" in reasoner.prompts[1][-1]["text"]


def test_without_rooms_the_action_isnt_offered():
    reasoner = ScriptedReasoner([decision({"type": "done", "summary": "ok"})])
    Orchestrator(FakePhone(), reasoner, AutoUI(), memory=FakeMemory(rooms="")).run("tell Ben hi on WhatsApp")
    assert "room_message" not in reasoner.system_prompts[0]


def test_room_message_validation():
    a = parse_action({"type": "room_message", "room": " Launch ", "to": "everyone", "text": " hi "})
    assert a.params == {"room": "launch", "text": "hi"}
    for bad in ({"room": "launch", "text": " "}, {"room": "../x", "text": "hi"}, {"room": "launch", "text": "x" * 2001}):
        with pytest.raises(ActionValidationError):
            parse_action({"type": "room_message", **bad})
