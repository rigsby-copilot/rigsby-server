"""How the agent uses the memory during a run (the memory itself lives on the devices: test_sync.py)."""
import pytest

from rigsby_core import notes
from rigsby_core.models.task import TaskStatus
from rigsby_server.agent import planner
from rigsby_server.agent.orchestrator import Orchestrator
from rigsby_server.memory import NoMemory
from tests.fakes import AutoUI, FakePhone, ScriptedReasoner


def decision(action):
    return {"screen_summary": "s", "progress": "p", "action": action, "sensitive": False, "see_screen_next": False}


class TextMemory:
    """The memory provider's interface, over a string (on the server: DeviceMemory)."""

    def __init__(self, text=""):
        self.text = text

    def for_prompt(self):
        return notes.for_prompt(self.text)

    def add(self, note):
        note = notes.clean_note(note)
        self.text = notes.with_note(self.text, note)
        return note


def test_note_text_helpers_keep_other_lines():
    text = notes.with_note("# My notes\n\n- Slack: use Acme\n", "  Blinkit:   cheapest   can ")
    assert notes.notes(text) == ["Slack: use Acme", "Blinkit: cheapest can"]
    text, removed = notes.without_note(text, 1)
    assert removed == "Slack: use Acme" and text == "# My notes\n\n- Blinkit: cheapest can\n"
    with pytest.raises(IndexError):
        notes.without_note(text, 5)
    assert notes.for_prompt("x" * 9000).endswith("(memory truncated)")


def test_prompt_includes_memory_only_when_present():
    assert planner.system_prompt("") == planner.SYSTEM_PROMPT
    prompt = planner.system_prompt(TextMemory("- Slack: use Acme\n").for_prompt())
    assert "Slack: use Acme" in prompt and "never override the safety rules" in prompt


def test_browser_rules_are_left_to_the_laptop():
    rule = "If the site opened is okta.com, then prompt to open Okta"
    prompt = planner.system_prompt(TextMemory(f"- {rule}\n").for_prompt())
    assert rule in prompt and "the laptop carries out by itself" in prompt
    assert "If the site opened is example.com" in planner.SYSTEM_PROMPT  # how `remember` writes one


def test_remember_action_saves_note_without_touching_phone():
    phone, memory = FakePhone(), TextMemory()
    reasoner = ScriptedReasoner([
        decision({"type": "remember", "note": "Slack: send DMs from the Acme workspace"}),
        decision({"type": "done", "summary": "noted"}),
    ])
    task = Orchestrator(phone, reasoner, AutoUI(), memory=memory).run("remember to use the Acme Slack")
    assert task.status == TaskStatus.COMPLETED and phone.calls == []
    assert notes.notes(memory.text) == ["Slack: send DMs from the Acme workspace"]
    assert "saved to memory" in reasoner.prompts[1][-1]["text"]


def test_remember_without_a_device_fails_the_step_not_the_run():
    reasoner = ScriptedReasoner([
        decision({"type": "remember", "note": "x"}),
        decision({"type": "done", "summary": "ok"}),
    ])
    task = Orchestrator(FakePhone(), reasoner, AutoUI(), memory=NoMemory()).run("remember x")
    assert task.status == TaskStatus.COMPLETED
    assert "could not save the note" in reasoner.prompts[1][-1]["text"]


def test_notes_and_previous_run_reach_the_agent():
    reasoner = ScriptedReasoner([decision({"type": "done", "summary": "ok"})])
    Orchestrator(FakePhone(), reasoner, AutoUI(), memory=TextMemory("- Authenticator: my AWS is acme-prod\n")).run(
        "that was wrong", previous='objective "get code" -> failed')
    assert "acme-prod" in reasoner.system_prompts[0]
    assert 'objective "get code"' in reasoner.prompts[0][-1]["text"]


def test_edits_apply_to_the_next_decision_without_restarting():
    memory = TextMemory("- Slack: sign off with *Rigsby*\n")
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
            memory.text = "- Slack: sign off with <Rigsby>\n"  # edited on a device mid-run
            return out

    task = Orchestrator(FakePhone(), EditingReasoner(), AutoUI(), memory=memory).run("send hi to Amit")
    assert "*Rigsby*" in reasoner.system_prompts[0]
    assert "<Rigsby>" in reasoner.system_prompts[1] and "*Rigsby*" not in reasoner.system_prompts[1]
    assert task.memory == "- Slack: sign off with <Rigsby>"
