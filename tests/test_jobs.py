"""Claude Code jobs through the server, end to end: a real server, laptop links that take jobs (their
runners are not started, so jobs stay queued unless a test says otherwise) and a fake phone. The
server stores nothing: everything here comes from the laptops."""

import json
import threading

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
    """A phone that hears about jobs and speaks voice commands."""

    def __init__(self, server, spoken=None):
        self.changes: list[dict] = []
        self.states: list[dict] = []
        self.voice: list[tuple[str, dict]] = []
        self.spoken = spoken
        self.asked: list[dict] = []
        self.cleared: list[str] = []
        self.reply = None      # what the user types or taps when asked
        self.outbox: dict = {}
        super().__init__(url(server), handler=self.handle)

    def _answer(self, ask_id):
        self.outbox = {"id": ask_id, **self.reply}
        self.ws.send(json.dumps({"type": "event", "name": "answer"}))

    def handle(self, path, body):
        if path == "/jobs/changed":
            self.changes.append(body["job"])
        elif path == "/jobs/state":
            self.states.append(body)
        elif path == "/voice/outbox":
            return "json", {"text": self.spoken}
        elif path == "/ui/ask":
            self.asked.append(body)
            if self.reply is not None:   # the user answers in the notification a moment later
                threading.Thread(target=self._answer, args=(body["id"],), daemon=True).start()
        elif path == "/ui/answer":
            return "json", self.outbox
        elif path == "/ui/ask_done":
            self.cleared.append(body["id"])
        elif path.startswith("/voice/"):
            self.voice.append((path, {k: v for k, v in body.items() if k != "request_id"}))
        return "json", {}

    def say(self):
        self.ws.send(json.dumps({"type": "event", "name": "voice"}))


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


# --- the agent hands work over, with the folder from memory ------------------------------------------------

class Notes:
    def __init__(self, text):
        self.text = text

    def for_prompt(self):
        return self.text

    def add(self, note):
        return note


def test_the_agent_takes_the_folder_from_memory_and_hands_the_job_over(two, tmp_path):
    from rigsby_core.models.task import TaskStatus
    from rigsby_server.agent.orchestrator import Orchestrator
    from rigsby_server.runs import RunJobs
    from tests.fakes import AutoUI, ScriptedReasoner
    from tests.test_orchestrator import decision

    server, mine, my_jobs, office, office_jobs = two
    project = tmp_path / "rigsby"
    project.mkdir()
    reasoner = ScriptedReasoner([
        decision({"type": "claude_code_job", "prompt": "Fix the login bug in rigsby and run its tests.",
                  "folder": str(project), "laptop": "office mac", "when": "in 2h"}),
        decision({"type": "done", "summary": "Handed to office mac"}),
    ])
    notes = Notes(f"- Projects: rigsby is at {project} on the office mac")
    task = Orchestrator(None, reasoner, AutoUI(), memory=notes, jobs=RunJobs(server.jobs, "phone")).run(
        "fix the login bug in rigsby in two hours", spoken=True)
    assert task.status == TaskStatus.COMPLETED
    assert "claude_code_job" in reasoner.system_prompts[0] and f"rigsby is at {project}" in reasoner.system_prompts[0]
    [job] = office_jobs.list()
    assert job.folder == str(project) and job.created_by == "phone" and job.run_at > 0
    assert "handed to office mac" in reasoner.prompts[1][-1]["text"]   # the agent sees where it went


def test_a_job_with_a_made_up_folder_is_refused_before_it_leaves(two):
    from rigsby_core.models.action import ActionValidationError, parse_action

    with pytest.raises(ActionValidationError):
        parse_action({"type": "claude_code_job", "prompt": "x", "folder": "rigsby"})
    action = parse_action({"type": "claude_code_job", "prompt": " x ", "folder": "~/code/app", "laptop": ""})
    assert action.params == {"prompt": "x", "folder": "~/code/app"}


def test_listing_and_cancelling_through_the_agent(two, tmp_path):
    from rigsby_server.runs import RunJobs

    server, mine, my_jobs, office, office_jobs = two
    jobs = RunJobs(server.jobs, None)
    created = jobs.create("tidy imports", str(tmp_path), when="tomorrow 9:00")
    assert created.ok and "scheduled for tomorrow 9:00" in created.message
    job_id = office_jobs.list()[0].id
    listing = jobs.list()
    assert "office mac: takes jobs" in listing.message and job_id in listing.message
    assert "test laptop: no jobs" in listing.message
    assert jobs.cancel(job_id).message.endswith("cancelled")
    refused = jobs.create("x", "/no/such/folder")
    assert not refused.ok and "no job was started" in refused.message


def test_the_agent_hands_over_a_repeating_job_that_looks_back(two, tmp_path):
    from rigsby_core.models.task import TaskStatus
    from rigsby_server.agent.orchestrator import Orchestrator
    from rigsby_server.runs import RunJobs
    from tests.fakes import AutoUI, ScriptedReasoner
    from tests.test_orchestrator import decision

    server, mine, my_jobs, office, office_jobs = two
    reasoner = ScriptedReasoner([
        decision({"type": "claude_code_job", "prompt": "Summarise the jobs.", "folder": str(tmp_path),
                  "when": "every day 7pm", "past": "24h"}),
        decision({"type": "claude_code_history", "past": "7d"}),
        decision({"type": "done", "summary": "Scheduled"}),
    ])
    # No phone: "every day" alone starts the run without one.
    task = Orchestrator(None, reasoner, AutoUI(), memory=Notes(""), jobs=RunJobs(server.jobs, "phone")).run(
        "every day at 7 pm tell me what happened")
    assert task.status == TaskStatus.COMPLETED
    [job] = office_jobs.list()
    assert job.repeat == "every day 19:00" and job.past_hours == 24 and job.status == QUEUED
    assert "repeats every day 19:00, until it is cancelled" in reasoner.prompts[1][-1]["text"]
    assert "0 past jobs" in reasoner.prompts[2][-1]["text"]   # a queued job isn't past
    assert RunJobs(server.jobs, None).cancel(job.id).message.endswith("it won't repeat any more")


def test_the_agent_goes_through_past_jobs(two, tmp_path):
    import time

    from rigsby_server.runs import RunJobs

    server, mine, my_jobs, office, office_jobs = two
    ids = {}
    for prompt, status, age, result in (("fix the login bug", "done", 2, "x" * 900 + " changed auth.py"),
                                        ("update docs", "failed", 72, "")):
        job = office_jobs.h_add({"prompt": prompt, "folder": str(tmp_path)})
        ids[prompt] = job["id"]
        with office_jobs._lock:
            kept = office_jobs._jobs[job["id"]]
            kept.status, kept.finished_at, kept.result = status, time.time() - age * 3600, result
    jobs = RunJobs(server.jobs, None)
    everything = jobs.history().message
    assert "2 past jobs" in everything and "done 2h ago" in everything and "failed 3d ago" in everything
    assert "changed auth.py" in everything and "x" * 600 not in everything
    assert "update docs" not in jobs.history(past="24h").message
    assert "1 past jobs" in jobs.history(query="LOGIN auth.py").message
    full = jobs.history(job_id=ids["fix the login bug"][:6])
    assert full.ok and "x" * 900 in full.message and "Asked: fix the login bug" in full.message
    assert not jobs.history(job_id="zzz").ok and not jobs.history(past="sometime").ok


def test_someone_elses_request_cannot_read_past_jobs(two, tmp_path):
    from rigsby_server.runs import RunJobs

    *_, office_jobs = two
    jobs = RunJobs(two[0].jobs, None, "room_request")
    assert not jobs.history().ok and not jobs.create("x", str(tmp_path), past="24h").ok
    assert office_jobs.list() == []


def test_a_laptop_that_would_drop_the_past_jobs_is_not_given_the_job(two, tmp_path, monkeypatch):
    server, mine, my_jobs, office, office_jobs = two
    monkeypatch.setattr(type(server.jobs), "laptops_state", lambda self: [
        {"key_id": "k", "name": "office mac", "available": True, "reason": "", "active": 0, "past": False}])
    for params in ({"laptop": "office mac"}, {}):
        with pytest.raises(RemoteError) as e:
            mine.request("jobs.create", {"prompt": "x", "past": "24h", **params}, timeout=30)
        assert e.value.kind == "outdated"


def test_the_cli_repeats_and_looks_back(two, tmp_path, monkeypatch, capsys):
    from rigsby_client import cli

    server, mine, my_jobs, office, office_jobs = two
    monkeypatch.setattr(cli, "_link", lambda: laptop(server))
    base = ["job", "report", "--dir", str(tmp_path)]
    assert cli.main(base + ["--every", "day 19:00", "--past", "7d"]) == 0
    [job] = office_jobs.list()
    assert job.repeat == "every day 19:00" and job.past_hours == 168
    capsys.readouterr()
    assert cli.main(["jobs"]) == 0 and "[every day 19:00] report" in capsys.readouterr().out
    assert cli.main(["jobs", "show", job.id]) == 0 and "Repeats: every day 19:00" in capsys.readouterr().out
    assert cli.main(["jobs", "cancel", job.id]) == 0 and "won't repeat" in capsys.readouterr().out
    assert cli.main(base + ["--at", "every weekday 9am"]) == 0
    assert office_jobs.list()[0].repeat == "every weekday 09:00"
    assert cli.main(base + ["--every", "month"]) == 1


# --- voice commands from the phone ------------------------------------------------------------------------

def test_a_voice_command_on_the_phone_starts_a_run_and_the_phone_hears_the_end(home):  # noqa: F811
    from rigsby_core.models.task import Task, TaskStatus

    seen = {}

    class Agent:
        def __init__(self, jobs):
            seen["jobs"] = jobs

        def run(self, objective, **kw):
            seen["objective"], seen["spoken"], seen["source"] = objective, kw.get("spoken"), kw.get("source")
            task = Task(objective=objective, max_steps=1)
            task.finish(TaskStatus.COMPLETED, "Handed to office mac")
            return task

    server = start_server(make_orchestrator=lambda phone, ui, cancel, **kw: Agent(kw.get("jobs")))
    phone = Phone(server, spoken="  fix the login   bug in rigsby ")
    assert wait_for(lambda: server.phone.connected)
    phone.say()
    assert wait_for(lambda: len(phone.voice) == 2, timeout=10)
    heard = dict(phone.voice)   # a quick run may end before "started" arrives: the phone takes either order
    s_body, f_body = heard["/voice/started"], heard["/voice/finished"]
    assert s_body["text"] == "fix the login bug in rigsby"
    assert f_body == {"run_id": s_body["run_id"], "status": "completed",
                                                         "summary": "Handed to office mac"}
    assert seen["objective"] == "fix the login bug in rigsby" and seen["spoken"] and seen["source"] == "phone"
    assert seen["jobs"].created_by == "phone"
    server.stop()


def test_a_command_typed_on_the_phone_starts_a_run_that_is_not_treated_as_speech(home):  # noqa: F811
    from rigsby_core.models.task import Task, TaskStatus

    seen = {}

    class Agent:
        def run(self, objective, **kw):
            seen["objective"], seen["spoken"], seen["source"] = objective, kw.get("spoken"), kw.get("source")
            task = Task(objective=objective, max_steps=1)
            task.finish(TaskStatus.COMPLETED, "Ordered")
            return task

    class TypingPhone(Phone):
        def handle(self, path, body):
            if path == "/voice/outbox":
                return "json", {"text": "order a Coca-Cola can on Blinkit", "spoken": False}
            return super().handle(path, body)

    server = start_server(make_orchestrator=lambda phone, ui, cancel, **kw: Agent())
    phone = TypingPhone(server)
    assert wait_for(lambda: server.phone.connected)
    phone.say()
    assert wait_for(lambda: len(phone.voice) == 2, timeout=10)
    assert seen == {"objective": "order a Coca-Cola can on Blinkit", "spoken": False, "source": "phone"}
    server.stop()


def test_the_phone_hears_when_it_was_not_caught(home):  # noqa: F811
    server = start_server()
    phone = Phone(server, spoken="   ")
    assert wait_for(lambda: server.phone.connected)
    phone.say()
    assert wait_for(lambda: phone.voice, timeout=10)
    assert phone.voice[0] == ("/voice/started", {"error": "Didn't catch anything."})
    server.stop()


# --- the portal (http://localhost:8766) shows the jobs on every laptop of the profile -------------------------

def test_the_portal_lists_jobs_across_laptops_and_cancels_one(two, tmp_path):
    from rigsby_client.portal.server import PortalServer, RemoteBackend
    from tests.portal_call import call

    server, mine, my_jobs, office, office_jobs = two
    job = mine.request("jobs.create", {"prompt": "nightly cleanup", "folder": str(tmp_path), "when": "in 2h"}, timeout=30)
    portal = PortalServer(None, RemoteBackend(mine), port=0)
    portal.start()
    try:
        status, body = call(portal, "GET", "/api/jobs")
        listing = json.loads(body)
        assert status == 200 and [j["id"] for j in listing["jobs"]] == [job["id"]]
        assert listing["jobs"][0]["laptop_name"] == "office mac"
        assert {lap["name"]: lap["available"] for lap in listing["laptops"]} == {"office mac": True, "test laptop": False}
        status, body = call(portal, "POST", f"/api/jobs/{job['id']}/cancel", {})
        assert status == 200 and json.loads(body)["status"] == CANCELLED
        status, _ = call(portal, "POST", "/api/jobs/not-an-id/cancel", {})
        assert status != 200
        status, _ = call(portal, "POST", f"/api/jobs/{job['id']}/cancel", {}, origin="https://evil.example")
        assert status == 403   # other websites can't cancel your jobs
    finally:
        portal.stop()


def test_the_phone_sees_the_jobs_on_every_laptop(two, tmp_path):
    server, mine, my_jobs, office, office_jobs = two
    job = mine.request("jobs.create", {"prompt": "nightly cleanup", "folder": str(tmp_path), "when": "in 2h"}, timeout=30)
    phone = Phone(server)
    assert wait_for(lambda: server.phone.connected)
    phone.ws.send(json.dumps({"type": "event", "name": "jobs"}))
    assert wait_for(lambda: phone.states, timeout=10)
    state = phone.states[0]
    assert [(j["id"], j["laptop_name"]) for j in state["jobs"]] == [(job["id"], "office mac")]
    assert {lap["name"] for lap in state["laptops"]} == {"office mac", "test laptop"}




# --- the shared job list, and starting and cancelling jobs from the phone ---------------------------------

def test_every_laptop_keeps_a_copy_so_an_offline_laptops_jobs_still_show(two, tmp_path):
    server, mine, my_jobs, office, office_jobs = two
    job = mine.request("jobs.create", {"prompt": "nightly tests", "folder": str(tmp_path), "when": "in 2h"}, timeout=30)
    assert wait_for(lambda: [j["id"] for j in my_jobs.others()] == [job["id"]], timeout=5)  # a copy here
    office.close()
    assert wait_for(lambda: len(server.laptops.connected()) == 1)
    listed = mine.request("jobs.list", {}, timeout=30)["jobs"]
    assert [(j["id"], j["laptop_name"], j["created_by"], j["laptop_online"]) for j in listed] == \
        [(job["id"], "office mac", "test laptop", False)]


def test_a_laptop_catches_up_on_jobs_it_missed_while_offline(two, tmp_path):
    server, mine, my_jobs, office, office_jobs = two
    mine.close()
    assert wait_for(lambda: len(server.laptops.connected()) == 1)
    job = office.request("jobs.create", {"prompt": "while you were away", "folder": str(tmp_path)}, timeout=30)
    back = ServerLink(ServerSettings(url(server), crypto.b64(LAPTOP_KEY), crypto.key_id(LAPTOP_KEY), 0))
    back.take_jobs(my_jobs)
    back.connect()
    assert wait_for(lambda: job["id"] in [j["id"] for j in my_jobs.others()], timeout=5)
    back.close()


def test_the_owners_copy_wins_over_a_stale_one(two, tmp_path):
    server, mine, my_jobs, office, office_jobs = two
    job = mine.request("jobs.create", {"prompt": "x", "folder": str(tmp_path), "run_at": 9e9}, timeout=30)
    assert wait_for(lambda: my_jobs.others(), timeout=5)
    my_jobs._others[job["id"]]["status"] = RUNNING   # a stale copy says running; the owner says queued
    listed = mine.request("jobs.list", {}, timeout=30)["jobs"]
    assert [(j["id"], j["status"], j["laptop_online"]) for j in listed] == [(job["id"], QUEUED, True)]


class ActingPhone(Phone):
    """A phone that starts and cancels jobs (its outbox) and hears how it went."""

    def __init__(self, server):
        self.action: dict = {}
        self.results: list[dict] = []
        super().__init__(server)

    def handle(self, path, body):
        if path == "/jobs/outbox":
            return "json", self.action
        if path == "/jobs/result":
            self.results.append({k: v for k, v in body.items() if k != "request_id"})
            return "json", {}
        return super().handle(path, body)

    def act(self, **action):
        self.action = action
        self.ws.send(json.dumps({"type": "event", "name": "job_action"}))


def test_the_phone_cancels_a_job_and_every_device_hears_it(two, tmp_path):
    server, mine, my_jobs, office, office_jobs = two
    phone = ActingPhone(server)
    assert wait_for(lambda: server.phone.connected)
    job = mine.request("jobs.create", {"prompt": "update the changelog", "laptop": "office mac",
                                       "folder": str(tmp_path), "when": "in 1h"}, timeout=30)
    phone.act(action="cancel", id=job["id"])
    assert wait_for(lambda: phone.results, timeout=10)
    assert phone.results[0]["ok"] and office_jobs.list()[0].status == CANCELLED
    assert wait_for(lambda: any(j["status"] == CANCELLED for j in phone.changes))   # every device hears it
    assert wait_for(lambda: phone.states, timeout=10)                                # and the fresh list follows


def test_the_phone_cannot_start_jobs_from_the_list_only_by_a_command(two, tmp_path):
    server, mine, my_jobs, office, office_jobs = two
    phone = ActingPhone(server)
    assert wait_for(lambda: server.phone.connected)
    phone.act(action="create", prompt="x", laptop="office mac")
    phone.ws.send(json.dumps({"type": "event", "name": "jobs"}))
    assert wait_for(lambda: phone.states, timeout=10)
    assert office_jobs.list() == [] and phone.results == []


def test_the_phone_is_told_when_it_cannot_cancel(two, tmp_path):
    server, mine, my_jobs, office, office_jobs = two
    phone = ActingPhone(server)
    assert wait_for(lambda: server.phone.connected)
    job = mine.request("jobs.create", {"prompt": "later", "folder": str(tmp_path), "run_at": 9e9}, timeout=30)
    office.close()
    assert wait_for(lambda: len(server.laptops.connected()) == 1)
    phone.act(action="cancel", id=job["id"])
    assert wait_for(lambda: phone.results, timeout=10)
    assert not phone.results[0]["ok"] and "isn't online" in phone.results[0]["message"]


def test_the_phone_always_gets_an_answer_even_when_listing_breaks(two, monkeypatch):
    server, mine, my_jobs, office, office_jobs = two
    monkeypatch.setattr(server.jobs, "list", lambda: 1 / 0)
    phone = ActingPhone(server)
    assert wait_for(lambda: server.phone.connected)
    phone.ws.send(json.dumps({"type": "event", "name": "jobs"}))
    assert wait_for(lambda: phone.states, timeout=10)
    assert phone.states[0]["jobs"] == [] and "couldn't list" in phone.states[0]["error"]

# --- questions in a run started on the phone are asked on the phone -------------------------------------

def phone_run(server_kwargs_holder):
    from rigsby_core.models.task import Task, TaskStatus

    class Agent:
        def __init__(self, ui):
            self.ui = ui

        def run(self, objective, **kw):
            folder = self.ui.ask("Where is the rigsby project?")
            approved = self.ui.confirm("Hand the job to office mac", ["edits files"])
            task = Task(objective=objective, max_steps=1)
            task.finish(TaskStatus.COMPLETED, f"folder={folder} approved={approved}")
            return task

    return lambda phone, ui, cancel, **kw: Agent(ui)


def test_a_run_started_on_the_phone_asks_on_the_phone(home):  # noqa: F811
    server = start_server(make_orchestrator=phone_run(None))
    phone = Phone(server, spoken="fix the login bug in rigsby")
    phone.reply = {"answer": "~/Documents/projects/rigsby", "approved": True}
    assert wait_for(lambda: server.phone.connected)
    phone.say()
    assert wait_for(lambda: any(p == "/voice/finished" for p, _ in phone.voice), timeout=10)
    finished = dict(phone.voice)["/voice/finished"]
    assert finished["summary"] == "folder=~/Documents/projects/rigsby approved=True"
    assert [(a["kind"], a["text"]) for a in phone.asked] == [
        ("question", "Where is the rigsby project?"), ("approval", "Hand the job to office mac")]
    assert phone.asked[1]["reasons"] == ["edits files"]
    log = json.dumps(server.activity.since(0))
    assert "asked the phone a question" in log and "Phone" in log and "rigsby project" not in log
    server.stop()


def test_an_unanswered_question_is_taken_off_the_phone(home, monkeypatch):  # noqa: F811
    from rigsby_server import laptops as laptops_module

    monkeypatch.setattr(laptops_module, "ANSWER_TIMEOUT", 0.5)
    monkeypatch.setattr(laptops_module, "APPROVAL_TIMEOUT", 0.5)
    server = start_server(make_orchestrator=phone_run(None))
    phone = Phone(server, spoken="fix it")   # the user never answers
    assert wait_for(lambda: server.phone.connected)
    phone.say()
    assert wait_for(lambda: any(p == "/voice/finished" for p, _ in phone.voice), timeout=10)
    assert dict(phone.voice)["/voice/finished"]["summary"] == "folder= approved=False"
    assert wait_for(lambda: len(phone.cleared) == 2) and phone.cleared == [a["id"] for a in phone.asked]
    server.stop()


def test_a_laptop_run_still_asks_the_laptop(home):  # noqa: F811
    from rigsby_server.laptops import RemoteUI
    from rigsby_server.phone_voice import PhoneAsker

    server = start_server()
    phone = Phone(server)
    assert wait_for(lambda: server.phone.connected)
    ui = RemoteUI(server.laptops, "r1", "some-laptop", threading.Event(), phone_asker=None)
    assert ui._on_phone() is False
    ui = RemoteUI(server.laptops, "r1", "phone", threading.Event(), phone_asker=PhoneAsker(server.phone))
    assert ui._on_phone() is True
    phone.ws.close()
    assert wait_for(lambda: not server.phone.connected)
    assert ui._on_phone() is False      # phone offline: the laptops get it
    server.stop()


# Claude Code sessions the user started directly (rigsby_client/claude_sessions.py) ----------------

class _Sessions:
    """Stands in for a laptop's ClaudeSessions."""

    entry = {"id": "abcdef123456", "origin": "direct", "prompt": "my private work", "status": RUNNING, "updated_at": 1.0}

    def shared(self):
        return [dict(self.entry)]

    def find(self, entry_id):
        return self.entry["id"].startswith(entry_id)


def test_direct_sessions_are_listed_but_not_cancelled(two):
    server, mine, my_jobs, office, office_jobs = two
    if not hasattr(office_jobs, "sessions"):
        pytest.skip("the installed rigsby has no direct sessions yet")
    office_jobs.sessions = _Sessions()
    [job] = mine.request("jobs.list", {}, timeout=30)["jobs"]
    assert (job["origin"], job["laptop_name"], job["laptop_online"]) == ("direct", "office mac", True)
    with pytest.raises(RemoteError) as e:
        mine.request("jobs.cancel", {"id": job["id"]}, timeout=30)
    assert e.value.kind == "direct_session"


def test_someone_elses_request_does_not_see_direct_sessions():
    from rigsby_server.runs import RunJobs

    class Relay:
        def list(self):
            return {"laptops": [], "jobs": [{**_Sessions.entry, "laptop_name": "mac"}]}

    assert "my private work" in RunJobs(Relay(), None).list().message
    assert "my private work" not in RunJobs(Relay(), None, "room_request").list().message
