import json

import httpx

from rigsby_server.agent.orchestrator import Orchestrator
from rigsby_server.connectors.slack import SlackConnector, with_signoff
from rigsby_core.models.task import StepResult, TaskStatus
from tests.fakes import AutoUI, FakePhone, ScriptedReasoner

HOOK = "https://hooks.slack.com/services/T0001/B0001/abcdefghijklmnop"


def decision(action, see=False):
    return {"screen_summary": "", "progress": "next", "action": action, "sensitive": False, "see_screen_next": see}


class SlackServer:
    """Stands in for hooks.slack.com: records each post, answers with `status`."""

    def __init__(self, status=200, body="ok", error=None):
        self.posts = []
        self.status, self.body, self.error = status, body, error

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.error is not None:
            raise self.error(f"failed for {request.url}", request=request)
        self.posts.append((str(request.url), json.loads(request.content)))
        return httpx.Response(self.status, text=self.body, headers={"content-type": "text/html"})


def connector(server=None, **keys):
    keys = {"webhooks": {"team": HOOK}, **keys}
    return SlackConnector.from_keys(keys, transport=httpx.MockTransport(server or SlackServer()))


# --- the webhooks ---------------------------------------------------------------------------

def test_posts_the_text_to_the_named_webhook():
    server = SlackServer()
    result = connector(server).send("#Team", "Deploy is done")
    assert result.ok and server.posts == [(HOOK, {"text": "Deploy is done"})]


def test_only_slack_webhooks_and_good_names_are_kept():
    keys = {"webhooks": {"team": HOOK, "evil": "https://example.com/hook", "local": "http://hooks.slack.com/services/x/y/z",
                         "bad name!": HOOK, "": HOOK}}
    assert SlackConnector.from_keys(keys).names == ["team"]
    assert SlackConnector.from_keys({"webhooks": {"evil": "https://example.com/x"}}) is None
    assert SlackConnector.from_keys(None) is None and SlackConnector.from_keys({"webhooks": "x"}) is None


def test_an_unknown_name_lists_the_real_ones_and_posts_nothing():
    server = SlackServer()
    result = connector(server).send("random", "hi")
    assert not result.ok and "team" in result.message and not server.posts


def test_a_revoked_webhook_is_reported_without_the_url():
    result = connector(SlackServer(status=404, body="no_service")).send("team", "hi")
    assert not result.ok and "NOT sent" in result.message and "revoked" in result.message
    assert HOOK not in result.message and "T0001" not in result.message


def test_network_errors_never_show_the_webhook_url():
    result = connector(SlackServer(error=httpx.ConnectError)).send("team", "hi")
    assert not result.ok and "NOT sent" in result.message and "hooks.slack.com" not in result.message
    result = connector(SlackServer(error=httpx.ReadTimeout)).send("team", "hi")
    assert not result.ok and "MAY have been posted" in result.message and "hooks.slack.com" not in result.message


# --- orchestrator --------------------------------------------------------------------------

class FakeSlack:
    def __init__(self, signoff="", names=("team", "launch")):
        self.calls = []
        self.signoff = signoff
        self.names = list(names)

    def final_text(self, to, text):
        return with_signoff(text, self.signoff)

    def close(self):
        pass

    def send(self, to, text):
        self.calls.append(("send", to, text))
        return StepResult(True, f"Slack message posted to {to}.")


class UntouchablePhone(FakePhone):
    def device_info(self):
        raise AssertionError("the phone should not be touched")

    def ui_tree(self):
        raise AssertionError("the phone should not be touched")


SLACK_RUN = [
    decision({"type": "slack_send", "to": "team", "text": "Running late"}),
    decision({"type": "done", "summary": "Told the team"}),
]


def test_slack_task_never_touches_the_phone():
    slack, ui = FakeSlack(), AutoUI(approve=True)
    reasoner = ScriptedReasoner(list(SLACK_RUN))
    task = Orchestrator(UntouchablePhone(), reasoner, ui, slack=slack).run("tell the team on Slack I'm running late")
    assert task.status == TaskStatus.COMPLETED
    assert slack.calls == [("send", "team", "Running late")]
    assert ui.confirmations and "team" in ui.confirmations[0][0]
    assert "PHONE: not looked at" in reasoner.prompts[0][-1]["text"]
    # The model is told the channels it can post to, by name.
    assert "slack_send" in reasoner.system_prompts[0] and "team, launch" in reasoner.system_prompts[0]
    assert "slack_lookup" not in reasoner.system_prompts[0]


def test_slack_works_without_a_paired_phone():
    task = Orchestrator(None, ScriptedReasoner(list(SLACK_RUN)), AutoUI(), slack=FakeSlack()).run(
        "slack the team that I'm late")
    assert task.status == TaskStatus.COMPLETED


def test_declined_slack_message_is_not_sent():
    slack = FakeSlack()
    reasoner = ScriptedReasoner([
        decision({"type": "slack_send", "to": "team", "text": "hi"}),
        decision({"type": "fail", "summary": "declined"}),
    ])
    Orchestrator(UntouchablePhone(), reasoner, AutoUI(approve=False), slack=slack).run("slack the team hi")
    assert not slack.calls
    assert "declined" in reasoner.prompts[1][-1]["text"]


def test_selected_text_goes_into_the_slack_message_exactly():
    slack = FakeSlack()
    reasoner = ScriptedReasoner([
        decision({"type": "slack_send", "to": "team", "text": "FYI: {{selected_text}}"}),
        decision({"type": "done", "summary": "sent"}),
    ])
    Orchestrator(UntouchablePhone(), reasoner, AutoUI(), slack=slack).run(
        "send this to the team on Slack", selected_text="line 1\n  line 2")
    assert ("send", "team", "FYI: line 1\n  line 2") in slack.calls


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


def test_without_slack_the_actions_are_not_offered_and_fail_cleanly():
    phone = FakePhone()
    reasoner = ScriptedReasoner([
        decision({"type": "slack_send", "to": "team", "text": "hi"}),
        decision({"type": "fail", "summary": "no slack"}),
    ])
    task = Orchestrator(phone, reasoner, AutoUI(), slack=None).run("tell the team on Slack hi")
    assert "slack_send" not in reasoner.system_prompts[0]
    assert "not set up" in task.steps[0].result.message and "rigsby slack add" in task.steps[0].result.message


# --- sign-off ------------------------------------------------------------------------------

SIGNOFF = "sent by rigsby, rahul's copilot"


def test_signoff_is_added_once():
    assert with_signoff("Deploy is done", SIGNOFF) == f"Deploy is done\n\n{SIGNOFF}"
    assert with_signoff(f"hi\n\n{SIGNOFF}", SIGNOFF) == f"hi\n\n{SIGNOFF}"
    assert with_signoff("hi", "") == "hi"


def test_messages_are_approved_and_posted_with_the_signoff():
    server = SlackServer()
    slack, ui = connector(server, signoff=SIGNOFF), AutoUI()
    reasoner = ScriptedReasoner([
        decision({"type": "slack_send", "to": "team", "text": "Deploy is done"}),
        decision({"type": "done", "summary": "sent"}),
    ])
    task = Orchestrator(UntouchablePhone(), reasoner, ui, slack=slack).run("tell the team on Slack the deploy is done")
    assert server.posts == [(HOOK, {"text": f"Deploy is done\n\n{SIGNOFF}"})]
    assert SIGNOFF in ui.confirmations[0][0]  # the user approves the exact text
    # Nothing the run keeps, or shows the model, holds the webhook URL.
    assert HOOK not in json.dumps(task.to_json()) and HOOK not in json.dumps(reasoner.prompts)
    assert HOOK not in "".join(reasoner.system_prompts)
