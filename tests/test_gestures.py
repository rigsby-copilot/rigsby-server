import pytest

from rigsby_server.agent.orchestrator import Orchestrator
from rigsby_core.models.action import ActionValidationError, parse_action
from rigsby_core.models.task import TaskStatus
from tests.fakes import AutoUI, FakePhone, ScriptedReasoner, tree

PHOTO = tree({"index": 0, "class": "ImageView", "bounds": [0, 400, 1080, 1400], "desc": "Photo"})
LIKE = tree({"index": 0, "class": "Button", "bounds": [0, 0, 200, 200], "text": "Post"})


def decision(action):
    return {"screen_summary": "", "progress": "next", "action": action, "sensitive": False, "see_screen_next": False}


def test_double_tap_on_element_hits_its_centre():
    phone = FakePhone(trees=[PHOTO])
    reasoner = ScriptedReasoner([decision({"type": "double_tap", "element": 0}),
                                 decision({"type": "done", "summary": "zoomed"})])
    task = Orchestrator(phone, reasoner, AutoUI()).run("zoom into the photo")
    assert task.status == TaskStatus.COMPLETED
    assert phone.calls == [("double_tap", 540, 900)]


def test_double_tap_coordinates_are_scaled_to_device():
    phone = FakePhone(width=1440, height=3200)
    reasoner = ScriptedReasoner([decision({"type": "double_tap", "x": 100, "y": 100}),
                                 decision({"type": "done", "summary": "ok"})])
    Orchestrator(phone, reasoner, AutoUI()).run("double tap")
    _, x, y = phone.calls[0]
    assert x > 100 and y > 100  # image space -> device pixels


def test_double_tap_on_a_commit_button_needs_approval():
    phone = FakePhone(trees=[LIKE])
    ui = AutoUI(approve=False)
    reasoner = ScriptedReasoner([decision({"type": "double_tap", "element": 0}),
                                 decision({"type": "fail", "summary": "declined"})])
    Orchestrator(phone, reasoner, ui).run("post it")
    assert phone.calls == [] and ui.confirmations


def test_double_tap_needs_a_target():
    with pytest.raises(ActionValidationError):
        parse_action({"type": "double_tap", "x": 5})
    assert parse_action({"type": "double_tap", "element": 3, "x": 1, "y": 2}).params == {"element": 3}


def test_lock_phone_ends_the_run_without_offering_to_unlock():
    phone = FakePhone(pattern_saved=True)
    ui = AutoUI()
    reasoner = ScriptedReasoner([decision({"type": "lock_phone"})])  # nothing scripted after: must not decide again
    task = Orchestrator(phone, reasoner, ui).run("lock my phone")
    assert task.status == TaskStatus.COMPLETED and task.summary == "Locked the phone."
    assert phone.calls == [("lock",)]
    assert not ui.confirmations  # no unlock offer afterwards


def test_lock_phone_in_a_slack_run_connects_the_phone_first():
    from tests.test_slack import FakeSlack
    phone = FakePhone()
    reasoner = ScriptedReasoner([decision({"type": "lock_phone"}), decision({"type": "lock_phone"})])
    task = Orchestrator(phone, reasoner, AutoUI(), slack=FakeSlack()).run("slack ravi then lock my phone")
    assert phone.calls == [("lock",)] and task.status == TaskStatus.COMPLETED


class OldAppPhone(FakePhone):
    def lock(self):
        from rigsby_core.connection import CommandError
        raise CommandError("not_found", "Unknown endpoint /device/lock")


@pytest.mark.parametrize("command", ["lock my phone", "Lock the phone.", "please lock the screen", "turn off the phone"])
def test_plain_lock_command_skips_claude(command):
    phone = FakePhone()
    reasoner = ScriptedReasoner([])  # any decision request would fail: there are none scripted
    task = Orchestrator(phone, reasoner, AutoUI()).run(command)
    assert task.status == TaskStatus.COMPLETED and phone.calls == [("lock",)]
    assert reasoner.prompts == []
    assert task.steps[0].action.type == "lock_phone"


def test_lock_as_part_of_a_bigger_command_goes_through_claude():
    phone = FakePhone()
    reasoner = ScriptedReasoner([decision({"type": "lock_phone"})])
    Orchestrator(phone, reasoner, AutoUI()).run("open blinkit and then lock my phone")
    assert len(reasoner.prompts) == 1


def test_out_of_date_phone_app_is_named_as_the_cause():
    task = Orchestrator(OldAppPhone(), ScriptedReasoner([]), AutoUI()).run("lock my phone")
    assert task.status == TaskStatus.FAILED and "out of date" in task.summary
