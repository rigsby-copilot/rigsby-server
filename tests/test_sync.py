"""Memory sync end to end: a real server, two laptops with their own git repos, the agent's memory.

The server stores none of it: every byte of memory lives in the laptops' repos."""
import threading
import time

from rigsby_core import config, crypto
from rigsby_core.models.task import TaskStatus
from rigsby_client.memory_repo import MemoryRepo
from rigsby_client.memory_sync import announce
from rigsby_client.server_link import ServerLink, ServerSettings, remote_run
from rigsby_server import devices
from rigsby_server.agent.orchestrator import Orchestrator
from rigsby_server.app import RigsbyServer
from rigsby_server.sync import legacy_path
from tests.fakes import AutoUI, FakePhone, ScriptedReasoner
from tests.test_server import ScriptedUI

KEY_A = crypto.derive_key("AAAA-BBBB-CCCC")
KEY_B = crypto.derive_key("DDDD-EEEE-FFFF")


def decision(action):
    return {"screen_summary": "s", "progress": "p", "action": action, "sensitive": False, "see_screen_next": False}


class Laptop:
    def __init__(self, server, key, repo_dir, name):
        devices.add("laptop", key, name)
        self.repo = MemoryRepo(repo_dir, name=name, email=f"{name}@x.io").ensure()
        self.conflicts = threading.Event()
        self.link = ServerLink(ServerSettings(f"ws://127.0.0.1:{server.port}", crypto.b64(key), crypto.key_id(key), 0))
        self.link.sync_on_connect = False
        self.link.memory_repo_factory = lambda: self.repo
        self.link.on_memory_conflict = self.conflicts.set
        self.link.connect()

    def sync(self):
        return announce(self.link)


def wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def setup(tmp_path, make_orchestrator=None):
    kwargs = {"make_orchestrator": make_orchestrator} if make_orchestrator else {}
    server = RigsbyServer("127.0.0.1", 0, **kwargs).start()
    return server, Laptop(server, KEY_A, tmp_path / "a", "a"), Laptop(server, KEY_B, tmp_path / "b", "b")


def test_a_new_laptop_gets_the_memory_from_one_that_has_it(tmp_path):
    server, a, b = setup(tmp_path)
    a.repo.add_note("Slack: use Acme")
    a.repo.add_note("Home is Indiranagar")
    assert b.sync() == {"transfers": 1, "conflicts": [], "devices": 2}
    assert b.repo.read() == a.repo.read() and b.repo.head() == a.repo.head()
    assert a.sync()["transfers"] == 0   # idempotent
    assert not (config.config_dir() / "memory.md").exists()
    server.stop()


def test_notes_added_on_both_laptops_offline_merge_and_converge(tmp_path):
    server, a, b = setup(tmp_path)
    a.repo.add_note("base")
    a.sync()
    a.repo.add_note("from a")
    b.repo.add_note("from b")
    b.sync()
    assert a.repo.head() == b.repo.head() and a.repo.read() == b.repo.read()
    assert sorted(a.repo.notes()) == ["base", "from a", "from b"]
    parents = a.repo._out("rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
    assert len(parents) == 2
    server.stop()


def test_a_real_conflict_asks_the_user_then_converges(tmp_path):
    server, a, b = setup(tmp_path)
    a.repo.add_note("Slack: use Acme")
    a.sync()
    a.repo.commit("- Slack: use Acme Corp\n", "edit a")
    b.repo.commit("- Slack: use Globex\n", "edit b")
    outcome = b.sync()
    assert outcome["conflicts"] and wait_for(lambda: a.conflicts.is_set() or b.conflicts.is_set())
    stuck = a if a.repo.pending_conflict() else b
    other = b if stuck is a else a
    assert stuck.repo.head() != other.repo.head()   # nothing overwritten while waiting
    stuck.repo.resolve("- Slack: Acme Corp for work, Globex otherwise\n")
    stuck.sync()
    assert other.repo.read() == stuck.repo.read() == "- Slack: Acme Corp for work, Globex otherwise\n"
    assert other.repo.head() == stuck.repo.head()
    server.stop()


def test_the_servers_old_memory_file_moves_to_a_device_and_is_deleted(tmp_path):
    legacy_path().parent.mkdir(parents=True, exist_ok=True)
    legacy_path().write_text("- From before: use Acme\n")
    server, a, b = setup(tmp_path)
    a.sync()
    assert not legacy_path().exists()
    assert a.repo.notes() == b.repo.notes() == ["From before: use Acme"]
    server.stop()


def test_the_agent_reads_and_writes_memory_through_the_laptop_that_started_the_run(tmp_path):
    reasoners = []

    def make(phone, ui, cancel, memory=None, **kw):
        reasoner = ScriptedReasoner([
            decision({"type": "remember", "note": "Blinkit: pick the cheapest can"}),
            decision({"type": "done", "summary": "ok"}),
        ])
        reasoners.append(reasoner)
        return Orchestrator(FakePhone(), reasoner, ui, cancel_event=cancel, memory=memory)

    server, a, b = setup(tmp_path, make)
    a.repo.add_note("Slack: use Acme")
    task = remote_run(a.link, "remember blinkit", ScriptedUI())
    assert task.status == TaskStatus.COMPLETED, task.summary
    assert "Slack: use Acme" in reasoners[0].system_prompts[0]
    assert a.repo.notes() == ["Slack: use Acme", "Blinkit: pick the cheapest can"]
    assert wait_for(lambda: b.repo.notes() == a.repo.notes())   # shared with the other laptop
    assert not (config.config_dir() / "memory.md").exists()
    server.stop()


# --- the phone's replica ---------------------------------------------------------------------------

class PhoneReplica:
    """What Rigsby Operator's MemoryReplica does, over a git repo: fast-forward only, never merges."""

    def __init__(self, path):
        self.repo = MemoryRepo(path, name="phone").ensure()

    def handle(self, path, body):
        if path == "/memory/state":
            return "json", {"head": self.repo.head(), "commits": self.repo.commits(), "conflict": False}
        if path == "/memory/bundle":
            data = self.repo.bundle(body.get("exclude") or [])
            return "json", {"bundle": crypto.b64(data) if data else None}
        if path == "/memory/apply":
            repo = self.repo
            with repo.lock:
                import tempfile
                from pathlib import Path
                with tempfile.TemporaryDirectory() as tmp:
                    f = Path(tmp) / "b.bundle"
                    f.write_bytes(crypto.unb64(body["bundle"]))
                    repo._git("fetch", "-q", str(f), "+main:refs/rigsby/peer")
                peer, head = repo._out("rev-parse", "refs/rigsby/peer"), repo.head()
                if head is None or repo._is_ancestor(head, peer):
                    repo._git("reset", "-q", "--hard", peer)
                    return "json", {"status": "fast_forward"}
                return "json", {"status": "up_to_date" if repo._is_ancestor(peer, head) else "deferred"}
        if path == "/memory/read":
            return "json", {"text": self.repo.read()}
        from tests.test_server import FakeOperator
        return FakeOperator.default(path, body)


def phone(server, tmp_path):
    from tests.test_server import PHONE_KEY, FakeOperator

    devices.add("phone", PHONE_KEY, "phone")
    replica = PhoneReplica(tmp_path / "phone")
    operator = FakeOperator(f"ws://127.0.0.1:{server.port}", handler=replica.handle)
    assert wait_for(lambda: server.phone.connected)
    return replica, operator


def test_the_phone_keeps_a_replica_that_a_new_laptop_can_recover_from(tmp_path):
    server = RigsbyServer("127.0.0.1", 0).start()
    a = Laptop(server, KEY_A, tmp_path / "a", "a")
    a.repo.add_note("Slack: use Acme")
    a.repo.add_note("Home is Indiranagar")
    replica, operator = phone(server, tmp_path)
    assert wait_for(lambda: replica.repo.head() == a.repo.head())   # synced when the phone connected
    a.link.close()
    assert wait_for(lambda: KEY_A not in [k for k in server.laptops.connected()] and
                    crypto.key_id(KEY_A) not in server.laptops.connected())
    b = Laptop(server, KEY_B, tmp_path / "b", "b")                  # every other laptop offline
    b.sync()
    assert b.repo.notes() == ["Slack: use Acme", "Home is Indiranagar"] and b.repo.head() == replica.repo.head()
    operator.close()
    server.stop()


def test_history_that_diverged_from_the_phone_is_merged_on_a_laptop(tmp_path):
    server = RigsbyServer("127.0.0.1", 0).start()
    a = Laptop(server, KEY_A, tmp_path / "a", "a")
    a.repo.add_note("base")
    replica, operator = phone(server, tmp_path)
    assert wait_for(lambda: replica.repo.head() == a.repo.head())
    a.link.close()
    assert wait_for(lambda: crypto.key_id(KEY_A) not in server.laptops.connected())
    replica.repo.add_note("from the phone's side")           # as if a laptop had pushed it there earlier
    b = Laptop(server, KEY_B, tmp_path / "b", "b")
    b.repo.add_note("unrelated start on b")                   # b's history shares nothing with the phone
    b.sync()
    assert "from the phone's side" in b.repo.notes() and "unrelated start on b" in b.repo.notes()
    assert replica.repo.head() == b.repo.head()                # the phone fast-forwarded to b's merge
    operator.close()
    server.stop()


def test_a_laptop_alone_is_told_nobody_else_was_online(tmp_path):
    """Sync happens only between devices connected at the same time; alone, `devices` is 1."""
    server, a, b = setup(tmp_path)
    b.link.close()
    assert wait_for(lambda: len(server.laptops.connected()) == 1)
    a.repo.add_note("only here")
    assert a.sync() == {"transfers": 0, "conflicts": [], "devices": 1}
    server.stop()
