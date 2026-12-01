import json

import httpx
import pytest

from rigsby_server.agent.orchestrator import Orchestrator
from rigsby_core.connection import OperatorError
from rigsby_server.connectors.slack import SlackConnector, with_signoff
from rigsby_core.models.task import StepResult, TaskStatus
from tests.fakes import AutoUI, FakePhone, ScriptedReasoner

USER = "xoxp-1111-2222-userSECRET"
BOT = "xoxb-1111-2222-botSECRET"


def decision(action, see=False):
    return {"screen_summary": "", "progress": "next", "action": action, "sensitive": False, "see_screen_next": see}


class SlackApi:
    """Stands in for slack.com/api: records (method, token, params); answers like Slack."""

    def __init__(self, fail=None, timeout=None):
        self.calls = []
        self.fail, self.timeout = fail or {}, timeout

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        params = json.loads(request.content or b"{}")
        self.calls.append((method, request.headers["authorization"].removeprefix("Bearer "), params))
        if method == self.timeout:
            raise httpx.ReadTimeout("slow", request=request)
        if method in self.fail:
            return httpx.Response(200, json={"ok": False, "error": self.fail[method], "needed": "chat:write"})
        if method == "users.list":
            return httpx.Response(200, json={"ok": True, "members": [
                {"id": "U123", "name": "ravi", "real_name": "Ravi Kumar", "profile": {"title": "Designer"}},
                {"id": "U999", "name": "ravibot", "is_bot": True},
                {"id": "U777", "name": "ravi.old", "deleted": True}]})
        if method == "conversations.list":
            return httpx.Response(200, json={"ok": True, "channels": [
                {"id": "C42", "name": "design", "is_member": True}, {"id": "C43", "name": "random"}]})
        if method == "conversations.open":
            return httpx.Response(200, json={"ok": True, "channel": {"id": "D555"}})
        if method == "chat.postMessage":
            return httpx.Response(200, json={"ok": True, "channel": params["channel"], "ts": "1.2"})
        return httpx.Response(200, json={"ok": False, "error": "unknown_method"})

    def sent(self):
        return [(token, p["channel"], p["text"]) for m, token, p in self.calls if m == "chat.postMessage"]


def connector(api=None, **keys):
    keys = {"user_token": USER, "bot_token": BOT, **keys}
    return SlackConnector.from_keys(keys, transport=httpx.MockTransport(api or SlackApi()))


# --- the Web API ----------------------------------------------------------------------------

def test_lookup_finds_people_and_channels_with_ids():
    api = SlackApi()
    slack = connector(api)
    found = slack.lookup("ravi").message
    assert "Ravi Kumar (person, Designer, @ravi) id=U123" in found and "U999" not in found and "U777" not in found
    assert "#design (channel) id=C42" in slack.lookup("design").message
    assert "No Slack match" in slack.lookup("zed").message
    assert [m for m, _, _ in api.calls].count("users.list") == 1     # listed once per run
    assert all(token == USER for _, token, _ in api.calls)


def test_a_dm_is_sent_as_you_in_your_conversation_with_them():
    api = SlackApi()
    result = connector(api).send("U123", "Running late")
    assert result.ok and "as you" in result.message
    assert api.sent() == [(USER, "D555", "Running late")]


def test_without_a_user_token_the_bot_sends():
    api = SlackApi()
    slack = connector(api, user_token="")
    assert not slack.as_user
    assert slack.send("C42", "hi").ok and api.sent() == [(BOT, "C42", "hi")]


def test_failures_are_explained_and_tokens_never_shown():
    result = connector(SlackApi(fail={"chat.postMessage": "missing_scope"})).send("C42", "hi")
    assert not result.ok and "NOT sent" in result.message and "chat:write" in result.message
    result = connector(SlackApi(fail={"chat.postMessage": "invalid_auth"})).send("C42", "hi")
    assert "rigsby slack setup" in result.message
    result = connector(SlackApi(timeout="chat.postMessage")).send("C42", "hi")
    assert not result.ok and "MAY have been sent" in result.message
    for r in (result,):
        assert "SECRET" not in r.message


def test_only_well_formed_tokens_are_used():
    assert SlackConnector.from_keys({"user_token": "xoxb-1111-2222-wrongkind", "bot_token": "nope"}) is None
    assert SlackConnector.from_keys(None) is None
    assert SlackConnector.from_keys({"bot_token": BOT}).bot_token == BOT


# --- orchestrator --------------------------------------------------------------------------

class FakeSlack:
    def __init__(self, signoff="", as_user=True):
        self.calls = []
        self.signoff = signoff
        self.as_user = as_user

    def final_text(self, to, text):
        return with_signoff(text, self.signoff)

    def close(self):
        pass

    def lookup(self, query):
        self.calls.append(("lookup", query))
        return StepResult(True, f"Slack matches for '{query}': Ravi Kumar (person) id=U123")

    def send(self, to, text):
        self.calls.append(("send", to, text))
        return StepResult(True, f"Slack message sent to {to}.")


class UntouchablePhone(FakePhone):
    def device_info(self):
        raise AssertionError("the phone should not be touched")

    def ui_tree(self):
        raise AssertionError("the phone should not be touched")


SLACK_RUN = [
    decision({"type": "slack_lookup", "query": "Ravi"}),
    decision({"type": "slack_send", "to": "U123", "to_name": "Ravi Kumar", "text": "Running late"}),
    decision({"type": "done", "summary": "Told Ravi"}),
]


def test_slack_task_never_touches_the_phone():
    slack, ui = FakeSlack(), AutoUI(approve=True)
    reasoner = ScriptedReasoner(list(SLACK_RUN))
    task = Orchestrator(UntouchablePhone(), reasoner, ui, slack=slack).run("tell Ravi on Slack I'm running late")
    assert task.status == TaskStatus.COMPLETED
    assert slack.calls == [("lookup", "Ravi"), ("send", "U123", "Running late")]
    assert ui.confirmations and "Ravi Kumar" in ui.confirmations[0][0]
    assert "as you" in ui.confirmations[0][1][0]
    assert "PHONE: not looked at" in reasoner.prompts[0][-1]["text"]
    assert "slack_lookup" in reasoner.system_prompts[0] and "send a Slack message as the user" in reasoner.system_prompts[0]


def test_the_model_is_told_when_messages_go_from_the_app():
    reasoner = ScriptedReasoner(list(SLACK_RUN))
    ui = AutoUI()
    Orchestrator(UntouchablePhone(), reasoner, ui, slack=FakeSlack(as_user=False)).run("tell Ravi on Slack hi")
    assert "as the user's Rigsby app" in reasoner.system_prompts[0]
    assert "from your Rigsby app" in ui.confirmations[0][1][0]


def test_slack_works_without_a_paired_phone():
    task = Orchestrator(None, ScriptedReasoner(list(SLACK_RUN)), AutoUI(), slack=FakeSlack()).run(
        "slack Ravi that I'm late")
    assert task.status == TaskStatus.COMPLETED


@pytest.mark.parametrize("objective", ['put a message "testing rigsby" on channel alaiy-hq', "DM Ravi that I'm late",
                                       "post the release notes in #alaiy-hq", "message Ravi I'm late"])
def test_a_message_that_does_not_say_slack_does_not_touch_the_phone(objective):
    slack, reasoner = FakeSlack(), ScriptedReasoner(list(SLACK_RUN))
    task = Orchestrator(UntouchablePhone(), reasoner, AutoUI(), slack=slack).run(objective)
    assert task.status == TaskStatus.COMPLETED and slack.calls[-1][0] == "send"
    assert "A message for a channel means Slack" in reasoner.system_prompts[0]


class UnreachablePhone(FakePhone):
    def device_info(self):
        raise OperatorError("The phone is not connected to the Rigsby server")


def test_an_unreachable_phone_does_not_stop_a_task_that_needs_none():
    for phone in (UnreachablePhone(), None):
        slack, reasoner = FakeSlack(), ScriptedReasoner(list(SLACK_RUN))
        task = Orchestrator(phone, reasoner, AutoUI(), slack=slack).run("let Ravi know I'm late")   # no word for it
        assert task.status == TaskStatus.COMPLETED and slack.calls[-1][0] == "send"
        assert "The phone can't be used now" in reasoner.prompts[0][-1]["text"]


def test_a_task_that_needs_an_unreachable_phone_says_so():
    reasoner = ScriptedReasoner([decision({"type": "launch_app", "app": "Blinkit"})])
    task = Orchestrator(UnreachablePhone(), reasoner, AutoUI(), slack=FakeSlack()).run("order a Coke on Blinkit")
    assert task.status == TaskStatus.FAILED and task.summary.startswith("Can't reach the phone: ")
    for objective in ("open Slack on my phone and scroll", "lock the phone"):   # plainly the phone: no model call
        task = Orchestrator(UnreachablePhone(), ScriptedReasoner([]), AutoUI(), jobs=object()).run(objective)
        assert task.status == TaskStatus.FAILED and "Can't reach the phone" in task.summary


def test_declined_slack_message_is_not_sent():
    slack = FakeSlack()
    reasoner = ScriptedReasoner([
        decision({"type": "slack_send", "to": "U123", "text": "hi"}),
        decision({"type": "fail", "summary": "declined"}),
    ])
    Orchestrator(UntouchablePhone(), reasoner, AutoUI(approve=False), slack=slack).run("slack Ravi hi")
    assert not slack.calls
    assert "declined" in reasoner.prompts[1][-1]["text"]


def test_selected_text_goes_into_the_slack_message_exactly():
    slack = FakeSlack()
    reasoner = ScriptedReasoner([
        decision({"type": "slack_send", "to": "U123", "text": "FYI: {{selected_text}}"}),
        decision({"type": "done", "summary": "sent"}),
    ])
    Orchestrator(UntouchablePhone(), reasoner, AutoUI(), slack=slack).run(
        "send this to Ravi on Slack", selected_text="line 1\n  line 2")
    assert ("send", "U123", "FYI: line 1\n  line 2") in slack.calls


def test_phone_action_in_a_slack_run_connects_the_phone_first():
    phone = FakePhone()
    reasoner = ScriptedReasoner([
        decision({"type": "launch_app", "app": "Blinkit"}),  # chosen blind: must not run
        decision({"type": "launch_app", "app": "Blinkit"}),
        decision({"type": "done", "summary": "ok"}),
    ])
    task = Orchestrator(phone, reasoner, AutoUI(), slack=FakeSlack()).run("check Slack, then open blinkit")
    assert task.status == TaskStatus.COMPLETED
    assert phone.calls == [("launch", "com.grofers.customerapp")]
    assert "not executed" in task.steps[0].result.message
    assert "PHONE: not looked at" not in reasoner.prompts[1][-1]["text"]
    assert phone.screenshots >= 1  # the model sees the screen when the phone first comes in


def test_non_slack_task_uses_the_phone_from_the_start():
    phone = FakePhone()
    reasoner = ScriptedReasoner([decision({"type": "done", "summary": "ok"})])
    Orchestrator(phone, reasoner, AutoUI(), slack=FakeSlack()).run("open blinkit")
    assert "PHONE: not looked at" not in reasoner.prompts[0][-1]["text"]


def test_without_slack_the_run_stops_instead_of_using_the_phone():
    phone = FakePhone()
    reasoner = ScriptedReasoner([decision({"type": "slack_send", "to": "myself", "text": "hello"})])
    task = Orchestrator(phone, reasoner, AutoUI(), slack=None).run("message hello to myself on Slack")
    assert "slack_send" not in reasoner.system_prompts[0]
    assert task.status == TaskStatus.FAILED and "rigsby slack setup" in task.summary
    assert phone.calls == []


def test_without_slack_opening_the_slack_app_on_the_phone_stops_too():
    phone = FakePhone()
    reasoner = ScriptedReasoner([
        decision({"type": "launch_app", "app": "Slack"}),
        decision({"type": "launch_app", "app": "Slack"}),
    ])
    task = Orchestrator(phone, reasoner, AutoUI(), slack=None).run("tell Ravi on Slack I'm late")
    assert task.status == TaskStatus.FAILED and "rigsby slack setup" in task.summary
    assert phone.calls == []


def test_without_slack_the_phone_is_used_when_asked_for():
    phone = FakePhone()
    reasoner = ScriptedReasoner([
        decision({"type": "launch_app", "app": "Slack"}),
        decision({"type": "done", "summary": "opened"}),
    ])
    task = Orchestrator(phone, reasoner, AutoUI(), slack=None).run("open Slack on my phone")
    assert task.status == TaskStatus.COMPLETED                 # not stopped: the user asked for the phone
    assert all("rigsby slack setup" not in (s.result.message or "") for s in task.steps)


def test_a_note_about_slack_still_works_without_slack():
    reasoner = ScriptedReasoner([decision({"type": "done", "summary": "noted"})])
    task = Orchestrator(FakePhone(), reasoner, AutoUI(), slack=None).run("remember to use the Acme Slack")
    assert task.status == TaskStatus.COMPLETED


# --- sign-off ------------------------------------------------------------------------------

SIGNOFF = "sent by rigsby, rahul's copilot"


def test_signoff_is_added_once():
    assert with_signoff("Deploy is done", SIGNOFF) == f"Deploy is done\n\n{SIGNOFF}"
    assert with_signoff(f"hi\n\n{SIGNOFF}", SIGNOFF) == f"hi\n\n{SIGNOFF}"
    assert with_signoff("hi", "") == "hi"


def test_messages_are_approved_and_sent_with_the_signoff():
    api = SlackApi()
    slack, ui = connector(api, signoff=SIGNOFF), AutoUI()
    reasoner = ScriptedReasoner([
        decision({"type": "slack_send", "to": "C42", "text": "Deploy is done"}),
        decision({"type": "done", "summary": "sent"}),
    ])
    task = Orchestrator(UntouchablePhone(), reasoner, ui, slack=slack).run("tell design on Slack the deploy is done")
    assert api.sent() == [(USER, "C42", f"Deploy is done\n\n{SIGNOFF}")]
    assert SIGNOFF in ui.confirmations[0][0]  # the user approves the exact text
    # Nothing the run keeps, or shows the model, holds a token.
    assert "SECRET" not in json.dumps(task.to_json()) + json.dumps(reasoner.prompts) + "".join(reasoner.system_prompts)
