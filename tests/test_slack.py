import json

from rigsby_server.agent.claude import ClaudeCLI, CLIResult
from rigsby_server.agent.orchestrator import Orchestrator
from rigsby_server.connectors.slack import (SlackSetup, with_signoff, classify, connector_state, render_matches, verify_send)
from rigsby_core.models.task import StepResult, TaskStatus
from tests.fakes import AutoUI, FakePhone, ScriptedReasoner

P = "mcp__claude_ai_Slack__"
SEND = P + "slack_send_message"


def decision(action, see=False):
    return {"screen_summary": "", "progress": "next", "action": action, "sensitive": False, "see_screen_next": see}


# --- tool classification -------------------------------------------------------------------

def test_classify_splits_lookup_send_and_the_rest():
    setup = classify([
        P + "slack_search_users", P + "slack_search_channels", P + "slack_read_channel",
        SEND, P + "slack_send_message_draft", P + "slack_schedule_message", P + "slack_create_canvas",
        "mcp__claude_ai_Other__send_message",
    ])
    assert setup.send_tools == [SEND]
    assert set(setup.lookup_tools) == {P + "slack_search_users", P + "slack_search_channels"}
    # Reading messages is not needed to find someone, so it is never allowed.
    assert set(setup.other_tools) == {P + "slack_send_message_draft", P + "slack_schedule_message",
                                      P + "slack_create_canvas", P + "slack_read_channel"}
    assert setup.usable


def test_real_connector_tools_split_as_expected():
    # The tool list the claude.ai Slack connector reported on 2026-11-26.
    names = """get_reactions list_channel_members list_user_channels read_canvas read_channel read_file read_list
    read_list_comments read_thread read_user_profile search_channels search_emojis search_public
    search_public_and_private search_users send_message add_list_comment add_list_record add_reaction
    complete_file_upload create_canvas create_conversation create_list get_file_upload_url schedule_message
    send_message_draft update_canvas update_list update_list_comment update_list_record""".split()
    setup = classify([P + "slack_" + n for n in names])
    assert setup.send_tools == [SEND]
    assert [t.split("slack_", 1)[1] for t in setup.lookup_tools] == [
        "list_channel_members", "list_user_channels", "read_user_profile", "search_channels", "search_users"]


def test_connector_state_reads_init_event():
    events = [{"type": "system", "subtype": "init", "tools": [SEND, "mcp__x__y"],
               "mcp_servers": [{"name": "claude.ai Slack", "status": "needs-auth"}]}]
    assert connector_state(events) == ("needs-auth", [SEND])
    assert connector_state([])[0] == "unknown"


def test_command_allows_only_listed_tools_and_keeps_connectors():
    cmd = ClaudeCLI(binary="claude", mcp=True, allowed_tools=[SEND]).command("sys", {"type": "object"})
    assert "--strict-mcp-config" not in cmd
    assert cmd[cmd.index("--tools") + 1] == ""
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert cmd[cmd.index("--allowedTools") + 1] == SEND
    assert "--dangerously-skip-permissions" not in cmd


# --- send verification ---------------------------------------------------------------------

def events_for(calls):
    """calls: [(tool name, input, is_error)]"""
    events = []
    for i, (name, tool_input, is_error) in enumerate(calls):
        events.append({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": f"t{i}", "name": name, "input": tool_input}]}})
        events.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"t{i}", "is_error": is_error, "content": "result"}]}})
    return events


def test_send_verified_from_the_actual_tool_call():
    result = CLIResult({"sent": True, "detail": "ok"},
                       events_for([(SEND, {"channel_id": "U1", "message": "hi there"}, False)]))
    assert verify_send(result, "U1", "hi there", [SEND]).ok


def test_model_claiming_success_without_a_call_is_not_trusted():
    result = CLIResult({"sent": True, "detail": "sent!"}, [])
    out = verify_send(result, "U1", "hi", [SEND])
    assert not out.ok and "never called" in out.message


def test_failed_tool_call_is_reported():
    result = CLIResult({"sent": False, "detail": ""}, events_for([(SEND, {"channel_id": "U1", "message": "hi"}, True)]))
    assert "NOT sent" in verify_send(result, "U1", "hi", [SEND]).message


def test_altered_text_or_recipient_is_flagged_and_not_resent():
    result = CLIResult({"sent": True}, events_for([(SEND, {"channel_id": "U2", "message": "hi"}, False)]))
    out = verify_send(result, "U1", "hi", [SEND])
    assert not out.ok and "Do not send it again" in out.message


def test_render_matches():
    text = render_matches("ravi", {"matches": [{"kind": "person", "name": "Ravi K", "id": "U1", "detail": "@ravi"}]})
    assert "Ravi K (person, @ravi) id=U1" in text
    assert "No Slack match" in render_matches("zed", {"matches": [], "note": "searched users"})


# --- orchestrator --------------------------------------------------------------------------

class FakeSlack:
    def __init__(self, signoff=""):
        self.calls = []
        self.workdir = None
        self.signoff = signoff

    def final_text(self, to, text):
        return with_signoff(text, self.signoff)

    def set_workdir(self, workdir):
        self.workdir = workdir

    def warm_up(self, which="lookup"):
        self.calls.append(("warm", which))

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
    assert ("send", "U123", "Running late") in slack.calls
    assert slack.calls[0] == ("warm", "lookup")  # connector warms while the first decision is made
    assert ui.confirmations and "Ravi Kumar" in ui.confirmations[0][0]
    assert "PHONE: not looked at" in reasoner.prompts[0][-1]["text"]
    assert "slack_send" in reasoner.system_prompts[0]


def test_slack_works_without_a_paired_phone():
    task = Orchestrator(None, ScriptedReasoner(list(SLACK_RUN)), AutoUI(), slack=FakeSlack()).run(
        "slack Ravi that I'm late")
    assert task.status == TaskStatus.COMPLETED


def test_declined_slack_message_is_not_sent():
    slack = FakeSlack()
    reasoner = ScriptedReasoner([
        decision({"type": "slack_send", "to": "U123", "text": "hi"}),
        decision({"type": "fail", "summary": "declined"}),
    ])
    Orchestrator(UntouchablePhone(), reasoner, AutoUI(approve=False), slack=slack).run("slack Ravi hi")
    assert not [c for c in slack.calls if c[0] == "send"]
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


def test_without_slack_the_actions_are_not_offered_and_fail_cleanly():
    phone = FakePhone()
    reasoner = ScriptedReasoner([
        decision({"type": "slack_send", "to": "U1", "text": "hi"}),
        decision({"type": "fail", "summary": "no slack"}),
    ])
    task = Orchestrator(phone, reasoner, AutoUI(), slack=None).run("tell Ravi on Slack hi")
    assert "slack_send" not in reasoner.system_prompts[0]
    assert "not set up" in task.steps[0].result.message


def test_send_events_round_trip_through_json():
    # The CLI hands us stream-json lines; make sure the event shapes we rely on parse from text.
    from rigsby_server.agent.claude import parse_events
    lines = "\n".join(json.dumps(e) for e in events_for([(SEND, {"channel_id": "U1", "message": "x"}, False)]))
    assert verify_send(CLIResult({}, parse_events(lines)), "U1", "x", [SEND]).ok


def test_setup_without_send_tool_is_not_usable():
    assert not SlackSetup(lookup_tools=[P + "slack_search_users"]).usable


# --- sign-off ------------------------------------------------------------------------------

SIGNOFF = "sent by rigsby, rahul's copilot"


def test_signoff_is_added_once():
    assert with_signoff("Deploy is done", SIGNOFF) == f"Deploy is done\n\n{SIGNOFF}"
    assert with_signoff(f"hi\n\n{SIGNOFF}", SIGNOFF) == f"hi\n\n{SIGNOFF}"
    assert with_signoff("hi", "") == "hi"


def test_channel_and_dm_messages_are_approved_and_sent_with_the_signoff():
    for to in ("C42", "U123"):
        slack, ui = FakeSlack(signoff=SIGNOFF), AutoUI()
        reasoner = ScriptedReasoner([
            decision({"type": "slack_send", "to": to, "text": "Deploy is done"}),
            decision({"type": "done", "summary": "sent"}),
        ])
        Orchestrator(UntouchablePhone(), reasoner, ui, slack=slack).run("tell them on Slack the deploy is done")
        assert ("send", to, f"Deploy is done\n\n{SIGNOFF}") in slack.calls
        assert SIGNOFF in ui.confirmations[0][0]  # the user approves the exact text


def test_old_config_name_is_still_read(tmp_path, monkeypatch):
    from rigsby_server.connectors import slack
    monkeypatch.setattr(slack, "setup_path", lambda: tmp_path / "slack.json")
    (tmp_path / "slack.json").write_text(json.dumps({"send_tools": [SEND], "channel_signoff": SIGNOFF}))
    assert slack.load_setup().signoff == SIGNOFF
