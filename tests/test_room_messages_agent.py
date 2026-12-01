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

    def room_message(self, room, to, text, kind="message"):
        self.sent.append((room, to, text) if kind == "message" else (kind, room, to, text))
        return {"id": "1a2b3c4d5e", "room": room, "to": ["ben@example.com"] if to else []}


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


def test_asking_another_rigsby_is_approved_and_only_asks():
    memory, ui = FakeMemory(), AutoUI(approve=True)
    reasoner = ScriptedReasoner([decision({"type": "room_request", "room": "launch", "to": "Ben",
                                           "text": "Run the staging deploy"}),
                                 decision({"type": "done", "summary": "Asked Ben's Rigsby"})])
    task = Orchestrator(UntouchablePhone(), reasoner, ui, memory=memory).run("ask Ben's Rigsby to run the deploy")
    assert task.status == TaskStatus.COMPLETED
    assert memory.sent == [("request", "launch", "Ben", "Run the staging deploy")]
    assert "Ask Ben's Rigsby in room launch" in ui.confirmations[0][0] and "only if they accept" in ui.confirmations[0][1][0]
    assert "runs only if they accept" in reasoner.prompts[1][-1]["text"]
    with pytest.raises(ActionValidationError):
        parse_action({"type": "room_request", "room": "launch", "to": "everyone", "text": "x"})


class FakeJobs:
    def __init__(self):
        self.created = []

    def create(self, prompt, folder, laptop, when, past):
        from rigsby_core.models.task import StepResult
        self.created.append(prompt)
        return StepResult(True, "queued")


def test_in_a_run_for_someone_elses_request_claude_code_jobs_are_always_asked():
    for source, expect_asked in (("cli", False), ("room_request", True)):
        jobs, ui = FakeJobs(), AutoUI(approve=False)
        reasoner = ScriptedReasoner([decision({"type": "claude_code_job", "prompt": "fix it", "folder": "~/code/x"}),
                                     decision({"type": "done", "summary": "ok"})])
        Orchestrator(UntouchablePhone(), reasoner, ui, memory=FakeMemory(), jobs=jobs).run(
            "fix the bug in the project", source=source)
        assert bool(ui.confirmations) == expect_asked
        assert jobs.created == ([] if expect_asked else ["fix it"])
