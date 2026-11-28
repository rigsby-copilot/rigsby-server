import pytest

from rigsby_server import memory
from rigsby_server.agent import planner
from rigsby_server.agent.orchestrator import Orchestrator
from rigsby_core.models.task import TaskStatus
from tests.fakes import AutoUI, FakePhone, ScriptedReasoner


def decision(action):
    return {"screen_summary": "s", "progress": "p", "action": action, "sensitive": False, "see_screen_next": False}


def test_add_list_forget_and_keep_other_lines():
    memory.write("# My notes\n\n- Slack: use Acme\n")
    memory.add("  Blinkit:   cheapest   can ")
    assert memory.notes() == ["Slack: use Acme", "Blinkit: cheapest can"]
    assert memory.forget(1) == "Slack: use Acme"
    assert memory.read() == "# My notes\n\n- Blinkit: cheapest can\n"
    with pytest.raises(IndexError):
        memory.forget(5)


def test_prompt_includes_memory_only_when_present():
    assert planner.system_prompt("") == planner.SYSTEM_PROMPT
    memory.add("Slack: use Acme")
    prompt = planner.system_prompt(memory.for_prompt())
    assert "Slack: use Acme" in prompt and "never override the safety rules" in prompt


def test_remember_action_saves_note_without_touching_phone():
    phone = FakePhone()
    reasoner = ScriptedReasoner([
        decision({"type": "remember", "note": "Slack: send DMs from the Acme workspace"}),
        decision({"type": "done", "summary": "noted"}),
    ])
    task = Orchestrator(phone, reasoner, AutoUI()).run("remember to use the Acme Slack")
    assert task.status == TaskStatus.COMPLETED
    assert phone.calls == []
    assert memory.notes() == ["Slack: send DMs from the Acme workspace"]
    assert "saved to memory" in reasoner.prompts[1][-1]["text"]


def test_notes_and_previous_run_reach_the_agent():
    memory.add("Authenticator: my AWS is acme-prod")
    reasoner = ScriptedReasoner([decision({"type": "done", "summary": "ok"})])
    Orchestrator(FakePhone(), reasoner, AutoUI()).run("that was wrong", previous='objective "get code" -> failed')
    assert "acme-prod" in reasoner.system_prompts[0]
    assert 'objective "get code"' in reasoner.prompts[0][-1]["text"]


def test_edits_apply_to_the_next_decision_without_restarting():
    memory.add("Slack: sign off with *Rigsby*")
    reasoner = ScriptedReasoner([
        decision({"type": "wait", "seconds": 1}),
        decision({"type": "done", "summary": "ok"}),
    ])

    class EditingReasoner:
        workdir = None
        prompts = reasoner.prompts
        system_prompts = reasoner.system_prompts

        def decide(self, system_prompt, content, schema):
            out = reasoner.decide(system_prompt, content, schema)
            memory.write("- Slack: sign off with <Rigsby>\n")  # edited in the portal mid-run
            return out

    task = Orchestrator(FakePhone(), EditingReasoner(), AutoUI()).run("send hi to Amit")
    assert "*Rigsby*" in reasoner.system_prompts[0]
    assert "<Rigsby>" in reasoner.system_prompts[1] and "*Rigsby*" not in reasoner.system_prompts[1]
    assert task.memory == "- Slack: sign off with <Rigsby>"
