"""Each email is its own profile on the server: its phone, laptops, memory, clipboard, jobs, runs and
history are its own. A real server, two profiles (Asha and Ben), each with a laptop."""

import json

import pytest

from rigsby_core import crypto
from rigsby_core.channel import RemoteError
from rigsby_core.models.task import Task, TaskStatus
from rigsby_client import clipboard
from rigsby_client.jobs import LaptopJobs
from rigsby_client.memory_repo import MemoryRepo
from rigsby_client.memory_sync import announce
from rigsby_client.server_link import ServerLink, ServerSettings
from rigsby_server import devices, history, profile
from tests.test_server import PHONE_KEY, FakeOperator, start_server, url, wait_for

ASHA_LAPTOP = crypto.derive_key("ABCD-EFGH-JKMN")
ASHA_PHONE = PHONE_KEY
BEN_LAPTOP = crypto.derive_key("GHJK-MNPQ-RSTV")
BEN_PHONE = crypto.derive_key("WXYZ-2345-6789")
ASHA, BEN = "asha@example.com", "ben@example.com"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("RIGSBY_HOME", str(tmp_path))
    profile.add(ASHA)
    profile.add(BEN)
    devices.add("laptop", ASHA_LAPTOP, "asha mac", email=ASHA)
    devices.add("laptop", BEN_LAPTOP, "ben mac", email=BEN)
    return tmp_path


def link(server, key, repo_dir=None, jobs=None):
    lk = ServerLink(ServerSettings(url(server), crypto.b64(key), crypto.key_id(key), 0))
    lk.sync_on_connect = False
    if repo_dir is not None:
        repo = MemoryRepo(repo_dir).ensure()
        lk.memory_repo_factory = lambda: repo
        lk.repo = repo
    if jobs is not None:
        lk.take_jobs(jobs)
    lk.connect()
    return lk


def test_a_laptop_reaches_only_its_own_profiles_phone(home):
    devices.add("phone", ASHA_PHONE, "asha pixel", email=ASHA)
    server = start_server()
    FakeOperator(url(server), key=ASHA_PHONE)
    asha, ben = link(server, ASHA_LAPTOP), link(server, BEN_LAPTOP)
    assert wait_for(lambda: server.profile(ASHA).phone.connected)
    assert asha.request("phone.call", {"path": "/device/info"})["data"]["model"] == "Pixel"
    with pytest.raises(RemoteError) as e:
        ben.request("phone.call", {"path": "/device/info"})
    assert "No phone is signed in to this profile" in str(e.value)
    assert asha.request("status")["phone_paired"] and not ben.request("status")["phone_paired"]
    asha.close(); ben.close(); server.stop()


def test_each_profile_has_its_own_phone(home):
    devices.add("phone", ASHA_PHONE, "asha pixel", email=ASHA)
    devices.add("phone", BEN_PHONE, "ben pixel", email=BEN)     # doesn't replace Asha's
    assert devices.phone(ASHA).name == "asha pixel" and devices.phone(BEN).name == "ben pixel"
    devices.add("phone", crypto.derive_key("MNPQ-RSTV-WXYZ"), "asha new", email=ASHA)
    assert devices.phone(ASHA).name == "asha new" and devices.phone(BEN).name == "ben pixel"


def test_memory_never_crosses_profiles(home, tmp_path):
    server = start_server()
    asha, ben = link(server, ASHA_LAPTOP, tmp_path / "a"), link(server, BEN_LAPTOP, tmp_path / "b")
    asha.repo.add_note("Asha's private note")
    assert announce(asha)["devices"] == 1          # alone in her profile: Ben's laptop isn't a peer
    assert ben.repo.read() == ""
    asha.close(); ben.close(); server.stop()


def test_the_clipboard_stays_in_the_profile(home, monkeypatch):
    got = []
    monkeypatch.setattr(clipboard, "write", got.append)
    server = start_server()
    asha, ben = link(server, ASHA_LAPTOP), link(server, BEN_LAPTOP)
    assert clipboard.send(asha, "secret") == {"delivered": 0, "to": []}
    assert got == []
    asha.close(); ben.close(); server.stop()


def test_jobs_stay_in_the_profile(home, tmp_path):
    server = start_server()
    ben_jobs = LaptopJobs(access=lambda: (True, ""), directory=tmp_path / "ben-jobs")
    asha, ben = link(server, ASHA_LAPTOP), link(server, BEN_LAPTOP, jobs=ben_jobs)
    with pytest.raises(RemoteError):     # Ben's laptop takes jobs, but not Asha's
        asha.request("jobs.create", {"prompt": "x"}, timeout=30)
    assert asha.request("jobs.list", {}, timeout=30) == {"jobs": [], "laptops": [
        {"key_id": crypto.key_id(ASHA_LAPTOP), "name": "asha mac", "available": False,
         "reason": "Rigsby isn't taking jobs there (update it, then rigsby start)", "active": 0}]}
    asha.close(); ben.close(); server.stop()


class Agent:
    def __init__(self, kw):
        self.kw = kw

    def run(self, objective, **kwargs):
        task = Task(objective=objective, max_steps=1)
        task.finish(TaskStatus.COMPLETED, "ok")
        return task


ASHA_KEYS = {"slack": {"user_token": "xoxp-asha-1111-secret", "bot_token": "xoxb-asha-2222-secret"},
             "github": {"token": "asha-token"}}


def test_runs_history_and_connectors_are_per_profile(home):
    seen = []
    server = start_server(make_orchestrator=lambda phone, ui, cancel, **kw: seen.append(kw) or Agent(kw))
    asha, ben = link(server, ASHA_LAPTOP), link(server, BEN_LAPTOP)
    asha.connector_keys = lambda: ASHA_KEYS      # Asha set up Slack and GitHub on her laptop; Ben, nothing
    # One run at a time per profile, not per server: both start at once.
    a = asha.request("run.start", {"objective": "asha's"})
    b = ben.request("run.start", {"objective": "ben's"})
    assert a["run_id"] != b["run_id"]
    assert wait_for(lambda: len(seen) == 2)
    by_root = {str(kw["run_root"]): kw for kw in seen}
    assert len(by_root) == 2 and all("profiles" in root for root in by_root)
    # Each run borrows only its own profile's keys, from its own laptops.
    keys = {str(kw["run_root"]) == str(server.profile(ASHA).run_root): kw.get("keys") for kw in seen}
    assert keys == {True: ASHA_KEYS, False: None}
    assert "connectors" not in ben.request("status")
    # History: each sees only its own folder.
    ben_root = server.profile(BEN).run_root
    (ben_root / "20261129-101010").mkdir(parents=True)
    (ben_root / "20261129-101010" / "task.json").write_text(json.dumps({"objective": "ben's run"}))
    assert [r["id"] for r in ben.request("runs.list", {})] == ["20261129-101010"]
    assert asha.request("runs.list", {}) == []
    assert asha.request("runs.get", {"id": "20261129-101010"}) is None
    asha.close(); ben.close(); server.stop()


def test_no_profile_sees_the_runs_from_before_profiles(home):
    root = history.config.runs_dir() / "20251101-090000"
    root.mkdir(parents=True)
    (root / "task.json").write_text(json.dumps({"objective": "old run"}))
    server = start_server()
    asha, ben = link(server, ASHA_LAPTOP), link(server, BEN_LAPTOP)
    assert asha.request("runs.list", {}) == [] and ben.request("runs.list", {}) == []
    asha.close(); ben.close(); server.stop()


def test_a_profile_json_from_before_still_loads(home):
    path = profile.profile_path()
    path.write_text(json.dumps({"emails": [ASHA, BEN], "owners": [ASHA]}))
    assert profile.emails() == [ASHA, BEN]
    profile.add("carol@example.com")
    assert json.loads(path.read_text()) == {"emails": [ASHA, BEN, "carol@example.com"], "allowlist": True}


def test_keys_come_from_the_starting_laptop_first_then_the_profiles_others():
    from rigsby_server.runs import connector_keys

    class Laptops:
        def connected(self):
            return ["old", "work", "home"]

        def request(self, key_id, method, params, timeout):
            if key_id == "old":
                raise RemoteError("unknown_method", "no connectors.get on this version")
            return {"work": {"slack": {"bot_token": "work"}},
                    "home": {"slack": {"bot_token": "home"}, "github": {"token": "t"}}}[key_id]

    assert connector_keys(Laptops(), "work") == {"slack": {"bot_token": "work"}, "github": {"token": "t"}}
    assert connector_keys(Laptops(), "home") == {"slack": {"bot_token": "home"}, "github": {"token": "t"}}
    assert connector_keys(Laptops(), None)["slack"] == {"bot_token": "work"}   # from the phone: any laptop


def test_signing_out_makes_the_server_forget_the_laptop(home, capsys):
    from rigsby_client import cli

    server = start_server()
    settings = ServerSettings(url(server), crypto.b64(BEN_LAPTOP), crypto.key_id(BEN_LAPTOP), 0, BEN)
    other = link(server, BEN_LAPTOP)                   # e.g. `rigsby start` still connected
    assert wait_for(lambda: crypto.key_id(BEN_LAPTOP) in server.profile(BEN).laptops.connected())
    assert cli._server_forgets(settings)
    assert devices.find("laptop", crypto.key_id(BEN_LAPTOP)) is None
    assert wait_for(lambda: crypto.key_id(BEN_LAPTOP) not in server.profile(BEN).laptops.connected())
    with pytest.raises(Exception):
        link(server, BEN_LAPTOP)                       # the key no longer gets in
    assert devices.find("laptop", crypto.key_id(ASHA_LAPTOP)) is not None   # nobody else is touched
    other.close(); server.stop()
