import json
import subprocess

import pytest

from rigsby_server.connectors.github import GitHub, GitHubSetup
from rigsby_server.agent.orchestrator import Orchestrator
from rigsby_server.agent.planner import DECISION_SCHEMA, system_prompt
from rigsby_core.models.action import ActionValidationError, parse_action
from rigsby_core.models.task import TaskStatus
from tests.fakes import AutoUI, FakePhone, ScriptedReasoner
from tests.test_slack import UntouchablePhone

RUN = {"databaseId": 7, "workflowName": "Deploy", "headBranch": "main", "event": "workflow_dispatch",
       "status": "queued", "conclusion": "", "createdAt": "2026-11-26T10:00:00Z",
       "url": "https://github.com/o/r/actions/runs/7"}


class FakeGh:
    """Records every gh argument list; answers by subcommand."""

    def __init__(self, fail_trigger=False):
        self.calls: list[list[str]] = []
        self.fail_trigger = fail_trigger

    def __call__(self, args):
        self.calls.append(args)
        out, code, err = "", 0, ""
        if args[:2] == ["workflow", "run"]:
            if self.fail_trigger:
                code, err = 1, "HTTP 422: Workflow does not have 'workflow_dispatch' trigger"
        elif args[:2] == ["workflow", "list"]:
            out = json.dumps([{"name": "Deploy", "path": ".github/workflows/deploy.yml", "state": "active"}])
        elif args[:2] == ["run", "list"]:
            out = json.dumps([RUN])
        elif args[0] == "api":
            out = json.dumps(["o/rigsby", "o/site", "other/rigsby-docs"])
        return subprocess.CompletedProcess(args, code, out, err)


def github(fake=None, default_repo=""):
    return GitHub(GitHubSetup(default_repo=default_repo), runner=fake or FakeGh(), run_lookup_delay=0)


def decision(action):
    return {"screen_summary": "", "progress": "next", "action": action, "sensitive": False, "see_screen_next": False}


# --- the gh commands -----------------------------------------------------------------------

def test_trigger_builds_a_safe_argument_list():
    fake = FakeGh()
    result = github(fake).trigger("o/r", "deploy.yml", "main", {"env": "prod"})
    assert fake.calls[0] == ["workflow", "run", "-R", "o/r", "--ref=main", "-f", "env=prod", "--", "deploy.yml"]
    assert "-F" not in fake.calls[0]  # -F would read files for "@path" values
    assert result.ok and "actions/runs/7" in result.message


def test_failed_trigger_is_reported_not_retried():
    fake = FakeGh(fail_trigger=True)
    result = github(fake).trigger("o/r", "ci.yml")
    assert not result.ok and "NOT started" in result.message and "workflow_dispatch" in result.message
    assert len(fake.calls) == 1


def test_reads():
    gh = github()
    assert "deploy.yml" in gh.workflows("o/r").message
    assert "queued" in gh.runs("o/r", "deploy.yml").message
    repos = gh.repos("rigsby").message
    assert "o/rigsby" in repos and "other/rigsby-docs" in repos and "o/site" not in repos


@pytest.mark.parametrize("bad", [
    {"repo": "--repo=x/y"}, {"repo": "o"}, {"workflow": "-h"}, {"workflow": "../../etc/passwd"},
    {"ref": "--help"}, {"ref": "a..b"}, {"inputs": {"-f": "x"}}, {"inputs": {"a": ["list"]}}, {"inputs": "env=prod"},
])
def test_arguments_that_could_be_flags_or_paths_are_rejected(bad):
    with pytest.raises(ActionValidationError):
        parse_action({"type": "github_run_workflow", "repo": "o/r", "workflow": "deploy.yml", **bad})


def test_input_values_are_strings():
    action = parse_action({"type": "github_run_workflow", "repo": "o/r", "workflow": "Deploy (prod)",
                           "inputs": {"dry_run": True, "count": 3}})
    assert action["inputs"] == {"dry_run": "true", "count": "3"}


def test_schema_and_prompt():
    assert "github_run_workflow" in DECISION_SCHEMA["properties"]["action"]["properties"]["type"]["enum"]
    assert "github_run_workflow" not in system_prompt()
    assert "Default repository when the user names none: o/r" in system_prompt(github=True, github_default_repo="o/r")


# --- orchestrator --------------------------------------------------------------------------

def test_github_task_runs_without_the_phone_after_approval():
    fake, ui = FakeGh(), AutoUI(approve=True)
    reasoner = ScriptedReasoner([
        decision({"type": "github_workflows", "repo": "o/r"}),
        decision({"type": "github_run_workflow", "repo": "o/r", "workflow": "deploy.yml", "ref": "main"}),
        decision({"type": "done", "summary": "Deploy started"}),
    ])
    task = Orchestrator(UntouchablePhone(), reasoner, ui, github=github(fake)).run("run the deploy workflow on github")
    assert task.status == TaskStatus.COMPLETED
    assert ["workflow", "run", "-R", "o/r", "--ref=main", "--", "deploy.yml"] in fake.calls
    assert len(ui.confirmations) == 1  # only the trigger asks; the lookup does not
    assert "deploy.yml" in ui.confirmations[0][0] and "o/r on main" in ui.confirmations[0][0]
    assert "PHONE: not looked at" in reasoner.prompts[0][-1]["text"]
    assert "github_run_workflow" in reasoner.system_prompts[0]


def test_declined_trigger_runs_nothing():
    fake = FakeGh()
    reasoner = ScriptedReasoner([
        decision({"type": "github_run_workflow", "repo": "o/r", "workflow": "deploy.yml"}),
        decision({"type": "fail", "summary": "declined"}),
    ])
    Orchestrator(UntouchablePhone(), reasoner, AutoUI(approve=False), github=github(fake)).run("trigger ci on github")
    assert not [c for c in fake.calls if c[:2] == ["workflow", "run"]]


def test_without_github_setup_the_actions_fail_cleanly():
    reasoner = ScriptedReasoner([
        decision({"type": "github_repos"}),
        decision({"type": "fail", "summary": "no github"}),
    ])
    task = Orchestrator(FakePhone(), reasoner, AutoUI()).run("list my github repos")
    assert "not set up" in task.steps[0].result.message
    assert "github_repos" not in reasoner.system_prompts[0]


@pytest.mark.parametrize("command", [
    "deploy rigsby to prod",
    "redeploy the site",
    "did the last build pass?",
    "trigger the release on git hub",
    "deploy on GitHub's rigsby repo",
])
def test_github_commands_without_the_word_github_still_skip_the_phone(command):
    reasoner = ScriptedReasoner([decision({"type": "done", "summary": "ok"})])
    task = Orchestrator(UntouchablePhone(), reasoner, AutoUI(), github=github()).run(command)
    assert task.status == TaskStatus.COMPLETED
    assert "PHONE: not looked at" in reasoner.prompts[0][-1]["text"]


def test_waiting_for_a_deploy_does_not_wake_the_phone():
    fake = FakeGh()
    reasoner = ScriptedReasoner([
        decision({"type": "github_run_workflow", "repo": "o/r", "workflow": "deploy.yml"}),
        decision({"type": "wait", "seconds": 0.01}),
        decision({"type": "github_runs", "repo": "o/r", "workflow": "deploy.yml"}),
        decision({"type": "done", "summary": "Deploy queued"}),
    ])
    task = Orchestrator(UntouchablePhone(), reasoner, AutoUI(), github=github(fake)).run("deploy rigsby on github")
    assert task.status == TaskStatus.COMPLETED
    assert task.steps[1].result.ok and "phone was not used" in task.steps[1].result.message
