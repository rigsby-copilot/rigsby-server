"""Claude Code jobs through the server, end to end: a real server, laptop links that take jobs (their
runners are not started, so jobs stay queued unless a test says otherwise) and a fake phone. The
server stores nothing: everything here comes from the laptops."""

import json

import pytest

from rigsby_core import crypto
from rigsby_core.channel import RemoteError
from rigsby_core.models.job import CANCELLED, QUEUED, RUNNING
from rigsby_client.jobs import LaptopJobs
from rigsby_client.server_link import ServerLink, ServerSettings
from rigsby_server import devices
from tests.test_server import LAPTOP_KEY, FakeOperator, home, laptop, start_server, url, wait_for  # noqa: F401

OTHER_KEY = crypto.derive_key("GHJK-MNPQ-RSTV")


def taking_laptop(server, tmp_path, key=LAPTOP_KEY, access=(True, ""), name="lap"):
    jobs = LaptopJobs(access=lambda: access, directory=tmp_path / name)
    link = ServerLink(ServerSettings(url(server), crypto.b64(key), crypto.key_id(key), 0))
    link.take_jobs(jobs)
    link.connect()
    return link, jobs


@pytest.fixture()
def two(home, tmp_path):  # noqa: F811
    devices.add("laptop", OTHER_KEY, "office mac")
    server = start_server()
    mine, my_jobs = taking_laptop(server, tmp_path, access=(False, "Claude Code is not installed on this laptop"))
    office, office_jobs = taking_laptop(server, tmp_path, key=OTHER_KEY, name="office")
    yield server, mine, my_jobs, office, office_jobs
    mine.close(); office.close(); server.stop()


class Phone(FakeOperator):
    def __init__(self, server, outbox=None):
        self.states: list[dict] = []
        self.changes: list[dict] = []
        self.outbox = outbox or {"action": "list"}
        super().__init__(url(server), handler=self.handle)

    def handle(self, path, body):
        if path == "/jobs/outbox":
            return "json", self.outbox
        if path == "/jobs/state":
            self.states.append(body)
        elif path == "/jobs/changed":
            self.changes.append(body["job"])
        return "json", {}

    def nudge(self):
        self.ws.send(json.dumps({"type": "event", "name": "jobs"}))


def test_a_job_goes_to_the_laptop_with_claude_code(two, tmp_path):
    server, mine, my_jobs, office, office_jobs = two
    job = mine.request("jobs.create", {"prompt": "update the README", "folder": str(tmp_path)}, timeout=30)
    assert job["laptop_name"] == "office mac" and job["created_by"] == "test laptop" and job["status"] == QUEUED
    assert [j.prompt for j in office_jobs.list()] == ["update the README"] and my_jobs.list() == []
    listing = mine.request("jobs.list", {}, timeout=30)
    assert [j["id"] for j in listing["jobs"]] == [job["id"]]
    laptops = {lap["name"]: lap for lap in listing["laptops"]}
    assert laptops["office mac"]["available"] and not laptops["test laptop"]["available"]
    assert "not installed" in laptops["test laptop"]["reason"]


def test_naming_a_laptop_without_claude_code_is_refused(two):
    server, mine, *_ = two
    with pytest.raises(RemoteError) as e:
        mine.request("jobs.create", {"prompt": "x", "laptop": "test laptop"}, timeout=30)
    assert e.value.kind == "no_claude_code" and "not installed" in e.value.message
    with pytest.raises(RemoteError) as e:
        mine.request("jobs.create", {"prompt": "x", "laptop": "nobody"}, timeout=30)
    assert e.value.kind == "not_found"


def test_no_laptop_with_claude_code_means_no_job(home, tmp_path):  # noqa: F811
    server = start_server()
    mine, _ = taking_laptop(server, tmp_path, access=(False, "Claude Code is not signed in on this laptop"))
    with pytest.raises(RemoteError) as e:
        mine.request("jobs.create", {"prompt": "x"}, timeout=30)
    assert e.value.kind == "no_claude_code" and "not signed in" in e.value.message
    mine.close(); server.stop()


def test_a_laptop_that_only_ran_a_short_command_takes_no_jobs(home):  # noqa: F811
    server = start_server()
    short = laptop(server)   # no job handlers: Rigsby isn't running there
    with pytest.raises(RemoteError) as e:
        short.request("jobs.create", {"prompt": "x"}, timeout=30)
    assert "isn't taking jobs" in e.value.message
    short.close(); server.stop()


def test_cancel_finds_the_laptop_that_has_the_job(two, tmp_path):
    server, mine, my_jobs, office, office_jobs = two
    job = mine.request("jobs.create", {"prompt": "later", "folder": str(tmp_path), "run_at": 9e9}, timeout=30)
    cancelled = mine.request("jobs.cancel", {"id": job["id"][:5]}, timeout=30)
    assert cancelled["status"] == CANCELLED and cancelled["laptop_name"] == "office mac"
    with pytest.raises(RemoteError):
        mine.request("jobs.cancel", {"id": "zzzzzz"}, timeout=30)


def test_changes_are_passed_on_to_the_other_devices_and_the_server_keeps_nothing(two, home, tmp_path):  # noqa: F811
    server, mine, my_jobs, office, office_jobs = two
    heard = []
    mine.on_job_changed = heard.append
    phone = Phone(server)
    assert wait_for(lambda: server.phone.connected)
    job = mine.request("jobs.create", {"prompt": "secret plan", "folder": str(tmp_path)}, timeout=30)
    office_jobs.cancel(job["id"])
    assert wait_for(lambda: any(j["status"] == CANCELLED for j in heard), timeout=5)
    assert wait_for(lambda: any(j["status"] == CANCELLED and j["laptop_name"] == "office mac" for j in phone.changes))
    log = json.dumps(server.activity.since(0))
    assert "handed a Claude Code job" in log and "secret plan" not in log
    assert not list((home / "config" / "server").glob("*job*"))  # nothing stored on the server


def test_the_phone_creates_a_job_and_gets_the_state_back(two, tmp_path):
    server, mine, my_jobs, office, office_jobs = two
    phone = Phone(server, outbox={"action": "create", "prompt": "fix the login bug", "folder": str(tmp_path)})
    assert wait_for(lambda: server.phone.connected)
    phone.nudge()
    assert wait_for(lambda: phone.states, timeout=10)
    state = phone.states[0]
    assert state["created"]["created_by"] == "phone" and state["created"]["laptop_name"] == "office mac"
    assert [j["prompt"] for j in state["jobs"]] == ["fix the login bug"]
    assert {lap["name"] for lap in state["laptops"]} == {"office mac", "test laptop"}


def test_the_phone_hears_why_a_job_was_refused(home, tmp_path):  # noqa: F811
    server = start_server()
    phone = Phone(server, outbox={"action": "create", "prompt": "x"})
    assert wait_for(lambda: server.phone.connected)
    phone.nudge()
    assert wait_for(lambda: phone.states, timeout=10)
    assert "No laptop with Claude Code" in phone.states[0]["error"] and phone.states[0]["jobs"] == []
    server.stop()


def test_running_jobs_are_listed_first(two, tmp_path):
    server, mine, my_jobs, office, office_jobs = two
    a = mine.request("jobs.create", {"prompt": "a", "folder": str(tmp_path), "run_at": 9e9}, timeout=30)
    b = mine.request("jobs.create", {"prompt": "b", "folder": str(tmp_path), "run_at": 9e9}, timeout=30)
    with office_jobs._lock:
        office_jobs._jobs[b["id"]].status = RUNNING
    assert [j["id"] for j in mine.request("jobs.list", {}, timeout=30)["jobs"]] == [b["id"], a["id"]]


def test_the_cli_hands_out_lists_and_cancels(two, tmp_path, monkeypatch, capsys):
    from rigsby_client import cli

    server, mine, my_jobs, office, office_jobs = two
    monkeypatch.setattr(cli, "_link", lambda: laptop(server))
    assert cli.main(["job", "tidy", "the", "imports", "--laptop", "office mac", "--dir", str(tmp_path), "--at", "in 2h"]) == 0
    out = capsys.readouterr().out
    assert "is on office mac" in out
    job_id = office_jobs.list()[0].id
    assert cli.main(["jobs"]) == 0
    out = capsys.readouterr().out
    assert "office mac: takes jobs" in out and "test laptop: no jobs: Claude Code is not installed" in out and job_id in out
    assert cli.main(["jobs", "show", job_id[:4]]) == 0 and "tidy the imports" in capsys.readouterr().out
    assert cli.main(["jobs", "cancel", job_id]) == 0 and "cancelled" in capsys.readouterr().out
    assert cli.main(["job", "x", "--laptop", "test laptop"]) == 1   # a clean message, not a traceback
    assert "can't take jobs" in capsys.readouterr().out
