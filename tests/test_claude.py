import json

import pytest

from rigsby_server.agent.claude import ClaudeCLI, ReasoningError, parse_cli_output


def test_command_disables_all_tools():
    cmd = ClaudeCLI(binary="claude").command("sys", {"type": "object"})
    assert cmd[cmd.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in cmd and "--no-session-persistence" in cmd
    assert "--dangerously-skip-permissions" not in cmd


def test_prefers_structured_output():
    lines = [
        json.dumps({"type": "system"}),
        json.dumps({"type": "result", "subtype": "success", "result": "", "structured_output": {"a": 1}}),
    ]
    assert parse_cli_output("\n".join(lines), "", 0) == {"a": 1}


def test_falls_back_to_json_in_text():
    line = json.dumps({"type": "result", "subtype": "success", "result": 'Sure:\n```json\n{"b": 2}\n```'})
    assert parse_cli_output(line, "", 0) == {"b": 2}


def test_errors_raise():
    with pytest.raises(ReasoningError):
        parse_cli_output("", "boom", 1)
    with pytest.raises(ReasoningError):
        parse_cli_output(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True}), "", 1)


FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys, time
with open(os.environ["SPAWN_LOG"], "a") as f:
    f.write(f"{os.getpid()}\n")
msg = json.loads(sys.stdin.readline())
text = msg["message"]["content"][0]["text"]
print(json.dumps({"type": "result", "subtype": "success", "result": "", "structured_output": {"echo": text}}))
'''


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    binary = tmp_path / "claude"
    binary.write_text(FAKE_CLAUDE)
    binary.chmod(0o755)
    log = tmp_path / "spawns"
    log.write_text("")
    monkeypatch.setenv("SPAWN_LOG", str(log))
    return binary, log


def ask(cli, text, system="sys"):
    return cli.decide(system, [{"type": "text", "text": text}], {"type": "object"})


def test_next_process_is_prewarmed_and_used(fake_claude):
    binary, log = fake_claude
    cli = ClaudeCLI(binary=str(binary))
    assert ask(cli, "one") == {"echo": "one"}
    warm = cli._warm[1]
    assert warm.poll() is None                      # started and waiting for input
    assert ask(cli, "two") == {"echo": "two"}       # answered by the warm process
    assert str(warm.pid) in log.read_text().split()
    cli.close()
    assert cli._warm is None


def test_changed_prompt_does_not_reuse_the_warm_process(fake_claude):
    binary, _ = fake_claude
    cli = ClaudeCLI(binary=str(binary))
    ask(cli, "one", system="notes v1")
    stale = cli._warm[1]
    assert ask(cli, "two", system="notes v2") == {"echo": "two"}
    assert stale.poll() is not None                 # discarded, not used
    cli.close()


def test_prewarm_can_be_turned_off(fake_claude):
    binary, _ = fake_claude
    cli = ClaudeCLI(binary=str(binary), prewarm=False)
    ask(cli, "one")
    assert cli._warm is None


def test_defaults_to_sonnet_unless_overridden(monkeypatch):
    monkeypatch.delenv("RIGSBY_MODEL", raising=False)
    cmd = ClaudeCLI(binary="claude").command("sys", {})
    assert cmd[cmd.index("--model") + 1] == "sonnet"
    assert ClaudeCLI(binary="claude", model="opus").model == "opus"
    monkeypatch.setenv("RIGSBY_MODEL", "haiku")
    assert ClaudeCLI(binary="claude").model == "haiku"
