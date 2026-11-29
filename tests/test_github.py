import json

import httpx
import pytest

from rigsby_server.connectors.github import GitHub, GitHubSetup
from rigsby_server.agent.orchestrator import Orchestrator
from rigsby_server.agent.planner import DECISION_SCHEMA, system_prompt
from rigsby_core.models.action import ActionValidationError, parse_action
from rigsby_core.models.task import TaskStatus
from tests.fakes import AutoUI, FakePhone, ScriptedReasoner
from tests.test_slack import UntouchablePhone

TOKEN = "github_pat_secret123"
RUN = {"id": 7, "name": "Deploy", "head_branch": "main", "event": "workflow_dispatch",
       "status": "queued", "conclusion": None, "created_at": "2026-11-26T10:00:00Z",
       "html_url": "https://github.com/o/r/actions/runs/7"}
WORKFLOWS = {"workflows": [{"id": 1, "name": "Deploy", "path": ".github/workflows/deploy.yml", "state": "active"}]}


class FakeApi:
    """Stands in for api.github.com: records (method, path, body); answers by path."""

    def __init__(self, fail_trigger=False, token=TOKEN):
        self.calls: list[tuple[str, str, object]] = []
        self.fail_trigger = fail_trigger
        self.token = token

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body))
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"message": "Bad credentials"})
        if request.method == "POST" and path.endswith("/dispatches"):
            if self.fail_trigger:
                return httpx.Response(422, json={"message": "Workflow does not have 'workflow_dispatch' trigger"})
            return httpx.Response(204)
        if path.endswith("/actions/workflows"):
            return httpx.Response(200, json=WORKFLOWS)
        if path.endswith("/runs"):
            return httpx.Response(200, json={"workflow_runs": [RUN]})
        if path == "/user/repos":
            return httpx.Response(200, json=[{"full_name": n} for n in ("o/rigsby", "o/site", "other/rigsby-docs")])
        if path == "/repos/o/r":
            return httpx.Response(200, json={"default_branch": "trunk"})
        return httpx.Response(404, json={"message": "Not Found"})

    def dispatches(self):
        return [c for c in self.calls if c[0] == "POST"]


def github(fake=None, default_repo="", token=TOKEN):
    gh = GitHub.from_keys({"token": token, "default_repo": default_repo}, transport=httpx.MockTransport(fake or FakeApi()))
    gh.run_lookup_delay = 0
    return gh


def decision(action):
    return {"screen_summary": "", "progress": "next", "action": action, "sensitive": False, "see_screen_next": False}


# --- the API requests ------------------------------------------------------------------------

def test_trigger_dispatches_with_the_ref_and_string_inputs():
    fake = FakeApi()
    result = github(fake).trigger("o/r", "deploy.yml", "main", {"env": "prod"})
    assert fake.dispatches() == [("POST", "/repos/o/r/actions/workflows/deploy.yml/dispatches",
                                  {"ref": "main", "inputs": {"env": "prod"}})]
    assert result.ok and "actions/runs/7" in result.message


def test_trigger_without_a_ref_uses_the_default_branch_and_names_resolve_to_files():
    fake = FakeApi()
    result = github(fake).trigger("o/r", "Deploy")
    assert fake.dispatches() == [("POST", "/repos/o/r/actions/workflows/deploy.yml/dispatches", {"ref": "trunk"})]
    assert result.ok and "on trunk" in result.message


def test_failed_trigger_is_reported_not_retried():
    fake = FakeApi(fail_trigger=True)
    result = github(fake).trigger("o/r", "ci.yml", "main")
    assert not result.ok and "NOT started" in result.message and "workflow_dispatch" in result.message
    assert len(fake.dispatches()) == 1


def test_a_bad_token_is_explained_and_never_shown():
    result = github(FakeApi(token="other")).repos(None)
    assert not result.ok and "rigsby github token" in result.message and TOKEN not in result.message


def test_keys_without_a_token_give_no_github():
    assert GitHub.from_keys({"default_repo": "o/r"}) is None and GitHub.from_keys(None) is None
    assert GitHub.from_keys({"token": "has spaces in it"}) is None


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
    fake, ui = FakeApi(), AutoUI(approve=True)
    reasoner = ScriptedReasoner([
        decision({"type": "github_workflows", "repo": "o/r"}),
        decision({"type": "github_run_workflow", "repo": "o/r", "workflow": "deploy.yml", "ref": "main"}),
        decision({"type": "done", "summary": "Deploy started"}),
    ])
    task = Orchestrator(UntouchablePhone(), reasoner, ui, github=github(fake)).run("run the deploy workflow on github")
    assert task.status == TaskStatus.COMPLETED
    assert fake.dispatches() == [("POST", "/repos/o/r/actions/workflows/deploy.yml/dispatches", {"ref": "main"})]
    assert len(ui.confirmations) == 1  # only the trigger asks; the lookup does not
    assert "deploy.yml" in ui.confirmations[0][0] and "o/r on main" in ui.confirmations[0][0]
    assert "PHONE: not looked at" in reasoner.prompts[0][-1]["text"]
    assert "github_run_workflow" in reasoner.system_prompts[0]


def test_declined_trigger_runs_nothing():
    fake = FakeApi()
    reasoner = ScriptedReasoner([
        decision({"type": "github_run_workflow", "repo": "o/r", "workflow": "deploy.yml"}),
        decision({"type": "fail", "summary": "declined"}),
    ])
    Orchestrator(UntouchablePhone(), reasoner, AutoUI(approve=False), github=github(fake)).run("trigger ci on github")
    assert not fake.dispatches()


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
    fake = FakeApi()
    reasoner = ScriptedReasoner([
        decision({"type": "github_run_workflow", "repo": "o/r", "workflow": "deploy.yml"}),
        decision({"type": "wait", "seconds": 0.01}),
        decision({"type": "github_runs", "repo": "o/r", "workflow": "deploy.yml"}),
        decision({"type": "done", "summary": "Deploy queued"}),
    ])
    task = Orchestrator(UntouchablePhone(), reasoner, AutoUI(), github=github(fake)).run("deploy rigsby on github")
    assert task.status == TaskStatus.COMPLETED
    assert task.steps[1].result.ok and "phone was not used" in task.steps[1].result.message
