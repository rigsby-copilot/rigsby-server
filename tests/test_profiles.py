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
    profile.add(ASHA, owner=True)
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


def test_runs_history_and_connectors_are_per_profile(home):
    seen = []
    server = start_server(make_orchestrator=lambda phone, ui, cancel, **kw: seen.append(kw) or Agent(kw))
    asha, ben = link(server, ASHA_LAPTOP), link(server, BEN_LAPTOP)
    # One run at a time per profile, not per server: both start at once.
    a = asha.request("run.start", {"objective": "asha's"})
    b = ben.request("run.start", {"objective": "ben's"})
    assert a["run_id"] != b["run_id"]
    assert wait_for(lambda: len(seen) == 2)
    by_root = {str(kw["run_root"]): kw for kw in seen}
    assert len(by_root) == 2 and all("profiles" in root for root in by_root)
    assert sorted("connectors" in kw for kw in seen) == [False, True]     # Ben (not an owner): none
    assert ben.request("status")["connectors"] == {"slack": False, "github": False, "atlas": False}
    # History: each sees only its own folder.
    ben_root = server.profile(BEN).run_root
    (ben_root / "20261129-101010").mkdir(parents=True)
    (ben_root / "20261129-101010" / "task.json").write_text(json.dumps({"objective": "ben's run"}))
    assert [r["id"] for r in ben.request("runs.list", {})] == ["20261129-101010"]
    assert asha.request("runs.list", {}) == []
    assert asha.request("runs.get", {"id": "20261129-101010"}) is None
    asha.close(); ben.close(); server.stop()


def test_owners_see_the_runs_from_before_profiles(home):
    root = history.config.runs_dir() / "20251101-090000"
    root.mkdir(parents=True)
    (root / "task.json").write_text(json.dumps({"objective": "old run"}))
    server = start_server()
    asha, ben = link(server, ASHA_LAPTOP), link(server, BEN_LAPTOP)
    assert [r["id"] for r in asha.request("runs.list", {})] == ["20251101-090000"]
    assert ben.request("runs.list", {}) == []
    asha.close(); ben.close(); server.stop()


def test_owners_default_to_everyone_from_before(home):
    path = profile.profile_path()
    path.write_text(json.dumps({"emails": [ASHA, BEN]}))   # a profile.json from before owners
    assert profile.is_owner(ASHA) and profile.is_owner(BEN)
    profile.add("carol@example.com")
    assert not profile.is_owner("carol@example.com") and profile.is_owner(BEN)
