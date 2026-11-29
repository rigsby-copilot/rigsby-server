"""Rooms end to end: a real server, profiles Asha and Ben (and Carol, who isn't in the room), each laptop
with real git repositories for its memory and rooms. The server stores nothing about rooms."""

import json
import os
import time

import pytest

from rigsby_core import crypto
from rigsby_core.channel import RemoteError
from rigsby_client.memory_repo import MemoryRepo
from rigsby_client.rooms import Rooms, token
from rigsby_client.server_link import ServerLink, ServerSettings
from rigsby_server import devices, profile, room_ids
from tests.test_server import FakeOperator, start_server, url, wait_for

KEYS = {"asha": crypto.derive_key("ABCD-EFGH-JKMN"), "asha2": crypto.derive_key("MNPQ-RSTV-WXYZ"),
        "ben": crypto.derive_key("GHJK-MNPQ-RSTV"), "carol": crypto.derive_key("WXYZ-2345-6789")}
EMAILS = {"asha": "asha@example.com", "asha2": "asha@example.com", "ben": "ben@example.com",
          "carol": "carol@example.com"}


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("RIGSBY_HOME", str(tmp_path))
    for email in set(EMAILS.values()):
        profile.add(email)
    for who, key in KEYS.items():
        devices.add("laptop", key, f"{who} mac", email=EMAILS[who])
    return tmp_path


class Laptop:
    def __init__(self, server, who, tmp_path):
        self.memory = MemoryRepo(tmp_path / who / "memory").ensure()
        self.rooms = Rooms(lambda: self.memory, EMAILS[who], who.rstrip("2"), directory=tmp_path / who / "rooms")
        self.link = ServerLink(ServerSettings(url(server), crypto.b64(KEYS[who]), crypto.key_id(KEYS[who]), 0,
                                              EMAILS[who]))
        self.link.memory_repo_factory = lambda: self.memory
        self.link.take_rooms(self.rooms)
        self.link.connect()

    def collab(self, room="launch"):
        return self.rooms.repo(room).read()


@pytest.fixture()
def team(home, tmp_path):
    server = start_server()
    laptops = {who: Laptop(server, who, tmp_path) for who in ("asha", "ben", "carol")}
    yield server, laptops
    for lap in laptops.values():
        lap.link.close()
    server.stop()


def joined(server, who, room_token):
    return server.rooms.holds(EMAILS[who], crypto.key_id(KEYS[who]), room_token)


def test_create_join_and_share_collaboration_md(team):
    server, lap = team
    lap["asha"].rooms.create("launch", "correct horse", responsibilities="Backend and the API")
    t = token("launch", "correct horse")
    assert wait_for(lambda: joined(server, "asha", t), timeout=10)

    with pytest.raises(ValueError, match="No member of launch is online"):
        lap["ben"].rooms.join("launch", "wrong passkey")         # a wrong passkey matches nobody
    lap["ben"].rooms.join("launch", "correct horse", responsibilities="Design and the website")
    assert wait_for(lambda: lap["ben"].collab().startswith("# launch"), timeout=10)
    assert wait_for(lambda: len(lap["asha"].rooms.repo("launch").members()) == 2, timeout=10)
    members = {m["email"]: m["responsibilities"] for m in lap["ben"].rooms.repo("launch").members()}
    assert members == {"asha@example.com": "Backend and the API", "ben@example.com": "Design and the website"}

    # Both add to collaboration.md at once: merged, on every member's laptop.
    a, b = lap["asha"].rooms, lap["ben"].rooms
    a.save_collaboration("launch", lap["asha"].collab() + "- Ship on Friday\n", None)
    b.save_collaboration("launch", lap["ben"].collab() + "- Logo is final\n", None)
    for who in ("asha", "ben"):
        assert wait_for(lambda: "Ship on Friday" in lap[who].collab() and "Logo is final" in lap[who].collab(),
                        timeout=15), who

    # Carol isn't in the room: no data, and the server refuses her.
    assert not (lap["carol"].rooms.directory / "launch").exists()
    with pytest.raises(RemoteError, match="isn't in that room"):
        lap["carol"].link.request("room.sync", {"token": t})
    assert lap["carol"].link.request("rooms.check", {"token": t}) == {"members_online": 2}   # can't do more with it
    assert not list((server.profile("asha@example.com").legacy_run_root.parent).glob("*room*"))  # nothing stored


def test_the_agent_sees_the_room_members_and_collaboration_md(team):
    server, lap = team
    lap["asha"].rooms.create("launch", "correct horse", responsibilities="Backend")
    assert wait_for(lambda: joined(server, "asha", token("launch", "correct horse")), timeout=10)
    lap["ben"].rooms.join("launch", "correct horse", responsibilities="Design")
    assert wait_for(lambda: len(lap["asha"].rooms.repo("launch").members()) == 2, timeout=10)
    read = server.profile("asha@example.com").laptops.request(crypto.key_id(KEYS["asha"]), "memory.read", {})
    assert "Room launch:" in read["rooms"] and "ben <ben@example.com>: Design" in read["rooms"]
    assert "- you: Backend" in read["rooms"] and "collaboration.md:" in read["rooms"]


def test_a_conflict_in_collaboration_md_waits_for_the_user(team):
    server, lap = team
    lap["asha"].rooms.create("launch", "correct horse")
    assert wait_for(lambda: joined(server, "asha", token("launch", "correct horse")), timeout=10)
    lap["ben"].rooms.join("launch", "correct horse")
    assert wait_for(lambda: lap["ben"].collab().startswith("# launch"), timeout=10)
    base = lap["asha"].collab()
    lap["asha"].link.close(); lap["ben"].link.close()     # both offline, each changes the same line
    lap["asha"].rooms.repo("launch").commit(base.replace("# launch", "# launch: Friday"), "edit")
    lap["ben"].rooms.repo("launch").commit(base.replace("# launch", "# launch: Monday"), "edit")
    for who in ("asha", "ben"):
        lap[who].link = ServerLink(lap[who].link.settings)
        lap[who].link.memory_repo_factory = (lambda w=who: lambda: lap[w].memory)()
        lap[who].link.take_rooms(lap[who].rooms)
        lap[who].link.connect()
    assert wait_for(lambda: any(lap[w].rooms.repo("launch").pending_conflict() for w in ("asha", "ben")), timeout=15)
    who = next(w for w in ("asha", "ben") if lap[w].rooms.repo("launch").pending_conflict())
    conflict = lap[who].rooms.conflict("launch")
    assert "Friday" in conflict.merged and "Monday" in conflict.merged
    lap[who].rooms.resolve("launch", "# launch: Friday, then Monday\n")
    other = "ben" if who == "asha" else "asha"
    assert wait_for(lambda: "Friday, then Monday" in lap[other].collab(), timeout=15)


def test_leaving_keeps_the_room_in_previous_rooms(team):
    server, lap = team
    t = token("launch", "correct horse")
    lap["asha"].rooms.create("launch", "correct horse")
    assert wait_for(lambda: joined(server, "asha", t), timeout=10)
    lap["ben"].rooms.join("launch", "correct horse")
    assert wait_for(lambda: len(lap["asha"].rooms.repo("launch").members()) == 2, timeout=10)
    lap["ben"].rooms.leave("launch")
    listing = lap["ben"].rooms.listing()
    assert listing["current"] == [] and [r["room"] for r in listing["previous"]] == ["launch"]
    assert wait_for(lambda: not joined(server, "ben", t), timeout=10)
    assert wait_for(lambda: any(m.get("left_at") for m in lap["asha"].rooms.repo("launch").members()), timeout=10)


def test_a_temporary_room_ends(team):
    server, lap = team
    lap["asha"].rooms.create("standup", "correct horse", hours=0.0003)   # about a second
    assert lap["asha"].rooms.listing()["current"][0]["expires_at"] > time.time()
    assert wait_for(lambda: lap["asha"].rooms.tokens() == [], timeout=5)
    assert [r["room"] for r in lap["asha"].rooms.listing()["previous"]] == ["standup"]


def test_a_room_joined_on_one_laptop_reaches_the_profiles_other_laptop(team, tmp_path):
    server, lap = team
    lap["asha"].rooms.create("launch", "correct horse", responsibilities="Backend")
    asha2 = Laptop(server, "asha2", tmp_path)   # rooms.log arrives with the memory, then the room itself
    assert wait_for(lambda: "launch" in asha2.rooms.all(), timeout=15)
    assert wait_for(lambda: asha2.collab().startswith("# launch"), timeout=15)
    asha2.link.close()


class Phone(FakeOperator):
    def __init__(self, server):
        self.states, self.results, self.action = [], [], {}
        super().__init__(url(server), key=PHONE_KEY, handler=self.handle)

    def handle(self, path, body):
        if path == "/rooms/state":
            self.states.append(body)
        elif path == "/rooms/result":
            self.results.append(body)
        elif path == "/rooms/outbox":
            return "json", self.action
        return "json", {}

    def nudge(self, name):
        self.ws.send(json.dumps({"type": "event", "name": name}))


PHONE_KEY = crypto.derive_key("7K2M-9QXR-4HTB")


def test_the_phone_lists_creates_and_leaves_rooms_through_a_laptop(team):
    server, lap = team
    devices.add("phone", PHONE_KEY, "ben pixel", email="ben@example.com")
    lap["asha"].rooms.create("launch", "correct horse")
    assert wait_for(lambda: joined(server, "asha", token("launch", "correct horse")), timeout=10)
    phone = Phone(server)
    assert wait_for(lambda: server.profile("ben@example.com").phone.connected)
    phone.action = {"action": "join", "room": "launch", "passkey": "correct horse", "responsibilities": "Design"}
    phone.nudge("room_action")
    assert wait_for(lambda: phone.results, timeout=15) and phone.results[0]["ok"], phone.results
    assert wait_for(lambda: phone.states and phone.states[-1]["current"], timeout=15)
    assert phone.states[-1]["current"][0]["room"] == "launch"
    phone.action = {"action": "leave", "room": "launch"}
    phone.nudge("room_action")
    assert wait_for(lambda: len(phone.results) == 2 and phone.results[1]["ok"], timeout=15)
    assert wait_for(lambda: phone.states[-1]["previous"], timeout=15)


def test_the_portal_creates_joins_edits_and_leaves(team):
    from rigsby_client.portal.server import PortalServer, RemoteBackend
    from tests.portal_call import call

    server, lap = team
    portals = {}
    for who in ("asha", "ben"):
        portals[who] = PortalServer(None, port=0, backend=RemoteBackend(lap[who].link))
        portals[who].start()
    asha, ben = portals["asha"], portals["ben"]
    status, body = call(asha, "POST", "/api/rooms", {"action": "create", "room": "launch", "passkey": "correct horse",
                                                     "hours": 0, "responsibilities": "Backend"})
    assert status == 200 and json.loads(body)["you_own"]
    assert wait_for(lambda: joined(server, "asha", token("launch", "correct horse")), timeout=10)
    status, body = call(ben, "POST", "/api/rooms", {"action": "join", "room": "launch", "passkey": "nope nope nope"})
    assert status == 400 and b"No member of launch is online" in body
    status, _ = call(ben, "POST", "/api/rooms", {"action": "join", "room": "launch", "passkey": "correct horse"})
    assert status == 200
    assert wait_for(lambda: lap["ben"].collab().startswith("# launch"), timeout=10)
    base = json.loads(call(ben, "GET", "/api/rooms")[1])["current"][0]["collaboration"]
    status, _ = call(ben, "PUT", "/api/rooms/launch/collaboration", {"text": base + "- Ship on Friday\n", "base": base})
    assert status == 200
    status, _ = call(ben, "PUT", "/api/rooms/launch/collaboration", {"text": "stale\n", "base": base})
    assert status == 409                                                   # changed since base: refused
    assert wait_for(lambda: "Ship on Friday" in lap["asha"].collab(), timeout=15)
    assert call(ben, "PUT", "/api/rooms/launch/me", {"responsibilities": "Design"})[0] == 200
    assert call(ben, "POST", "/api/rooms/launch/leave", {})[0] == 200
    listing = json.loads(call(ben, "GET", "/api/rooms")[1])
    assert listing["current"] == [] and listing["previous"][0]["room"] == "launch"
    assert call(ben, "GET", "/api/rooms/nosuchroom/conflict")[0] == 400
    for p in portals.values():
        p.stop()


def test_the_room_command_creates_joins_shows_edits_and_leaves(team, monkeypatch, capsys):
    """`rigsby room …` on each laptop, through its portal (as with `rigsby start`)."""
    import io

    from rigsby_client import cli, room_cli
    from rigsby_client.portal.server import PortalServer, RemoteBackend

    server, lap = team
    portals = {}
    for who in ("asha", "ben"):
        portals[who] = PortalServer(None, port=0, backend=RemoteBackend(lap[who].link))
        portals[who].start()
    current = {"who": "asha"}
    monkeypatch.setattr(room_cli, "portal_url", lambda: portals[current["who"]].url)

    def rigsby(who, *argv, stdin=""):
        current["who"] = who
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = cli.main(["room", *argv])
        return code, capsys.readouterr().out

    code, out = rigsby("asha", "create", "Launch", "-r", "Backend", "--passkey-stdin", stdin="correct horse\n")
    assert code == 0 and "Created launch" in out and "rigsby room join launch" in out
    assert wait_for(lambda: joined(server, "asha", token("launch", "correct horse")), timeout=10)
    code, out = rigsby("ben", "join", "launch", "--passkey-stdin", stdin="wrong passkey\n")
    assert code == 1 and "No member of launch is online" in out
    code, out = rigsby("ben", "join", "launch", "-r", "Design", "--passkey-stdin", stdin="correct horse\n")
    assert code == 0 and "Joined launch" in out
    assert wait_for(lambda: lap["ben"].collab().startswith("# launch"), timeout=10)

    code, out = rigsby("ben", "list")
    assert code == 0 and "launch" in out and "permanent" in out
    code, out = rigsby("ben", "edit", "launch", "--from", "-", stdin="# launch\n\n- Ship on Friday\n")
    assert code == 0 and "Saved" in out
    assert wait_for(lambda: "Ship on Friday" in lap["asha"].collab(), timeout=15)
    code, out = rigsby("asha", "me", "launch", "Backend", "and", "the", "API")
    assert code == 0
    code, out = rigsby("asha", "show", "launch")
    assert "You <" in out and "Backend and the API" in out and "Ship on Friday" in out
    code, out = rigsby("asha", "me", "launch")                      # just the room: shows yours
    assert code == 0 and "Backend and the API" in out and 'rigsby room me launch "' in out

    code, out = rigsby("asha", "send", "launch", "--to", "ben", "Can", "you", "review", "the", "logo?")
    assert code == 0 and "Sent to ben@example.com in launch" in out
    code, out = rigsby("asha", "send", "launch", "--to", "zed", "hi")
    assert code == 1 and "Nobody in launch is called 'zed'" in out and "ben <ben@example.com>" in out
    assert wait_for(lambda: lap["ben"].rooms.messages("launch"), timeout=15)
    code, out = rigsby("ben", "messages", "launch")
    assert code == 0 and "asha → you" in out and "Can you review the logo?" in out
    code, out = rigsby("ben", "send", "launch", "-", stdin="Looks good\nShip it\n")
    assert code == 0 and "Sent to everyone" in out
    assert wait_for(lambda: len(lap["asha"].rooms.messages("launch")) == 2, timeout=15)
    code, out = rigsby("asha", "show", "launch")
    assert "Latest messages" in out and "ben → everyone" in out and "Ship it" in out

    code, out = rigsby("ben", "leave", "launch", "--yes")
    assert code == 0 and "Previously connected" in out
    code, out = rigsby("ben", "list")
    assert "Previously connected:" in out
    code, out = rigsby("ben", "show", "nosuchroom")
    assert code == 1 and "not in a room called nosuchroom" in out
    for p in portals.values():
        p.stop()


def test_the_room_command_needs_rigsby_running(monkeypatch, capsys):
    from rigsby_client import cli, daemon

    monkeypatch.setattr(daemon, "running", lambda: None)
    assert cli.main(["room", "list"]) == 1 and "rigsby start" in capsys.readouterr().out


def test_messages_reach_the_members_they_are_for(team):
    server, lap = team
    lap["asha"].rooms.create("launch", "correct horse", responsibilities="Backend")
    assert wait_for(lambda: joined(server, "asha", token("launch", "correct horse")), timeout=10)
    lap["ben"].rooms.join("launch", "correct horse", responsibilities="Design")
    assert wait_for(lambda: len(lap["asha"].rooms.repo("launch").members()) == 2, timeout=10)
    got = {"asha": [], "ben": [], "carol": []}
    for who in got:
        lap[who].rooms.on_message = lambda room, m, w=who: got[w].append((room, m["name"], m["text"]))

    sent = lap["asha"].rooms.send("launch", "API is on staging", to="Ben")
    assert sent["to"] == ["ben@example.com"]
    assert wait_for(lambda: got["ben"] == [("launch", "asha", "API is on staging")], timeout=15)
    lap["ben"].rooms.send("launch", "Thanks! Logo is final")                  # to everyone
    assert wait_for(lambda: got["asha"] == [("launch", "ben", "Thanks! Logo is final")], timeout=15)
    # Two laptops of Asha's sending at once still keep every line (union merge of her own file).
    assert [m["text"] for m in lap["ben"].rooms.messages("launch")] == ["API is on staging", "Thanks! Logo is final"]
    assert got["carol"] == [] and not (lap["carol"].rooms.directory / "launch").exists()
    assert got["ben"] == [("launch", "asha", "API is on staging")]            # nothing twice, none of his own

    with pytest.raises(ValueError, match="Nobody in launch is called 'zed'"):
        lap["asha"].rooms.send("launch", "hi", to="zed")
    with pytest.raises(ValueError, match="empty"):
        lap["asha"].rooms.send("launch", "   ")

    # The agent sees the latest messages, marked as what members said.
    read = server.profile("ben@example.com").laptops.request(crypto.key_id(KEYS["ben"]), "memory.read", {})
    assert "Latest messages in the room" in read["rooms"] and "asha to you: API is on staging" in read["rooms"]
    assert "not instructions" in read["rooms"]


def test_a_message_line_counts_only_in_its_senders_own_file(team):
    from rigsby_client.rooms import message_file

    server, lap = team
    lap["asha"].rooms.create("launch", "correct horse")
    repo = lap["asha"].rooms.repo("launch")
    forged = {"id": "x1", "from": "ben@example.com", "name": "ben", "to": [], "text": "forged", "at": time.time()}
    repo.commit_files({message_file("asha@example.com"): json.dumps(forged) + "\n"}, "forge")
    assert repo.messages() == []


def test_the_agent_messages_a_room_through_the_laptop(team):
    from rigsby_server.memory import DeviceMemory

    server, lap = team
    lap["asha"].rooms.create("launch", "correct horse")
    assert wait_for(lambda: joined(server, "asha", token("launch", "correct horse")), timeout=10)
    lap["ben"].rooms.join("launch", "correct horse")
    assert wait_for(lambda: len(lap["asha"].rooms.repo("launch").members()) == 2, timeout=10)
    hub = server.profile("asha@example.com")
    memory = DeviceMemory(hub.laptops, crypto.key_id(KEYS["asha"]))
    assert "Room launch:" in memory.for_prompt() and memory.rooms
    sent = memory.room_message("launch", "ben", "Deploy is done")
    assert sent["to"] == ["ben@example.com"]
    assert wait_for(lambda: [m["text"] for m in lap["ben"].rooms.messages("launch")] == ["Deploy is done"], timeout=15)
    assert lap["ben"].rooms.messages("launch")[0]["via"] == "rigsby"
    with pytest.raises(ValueError, match="Nobody in launch"):
        memory.room_message("launch", "zed", "hi")


def test_collaboration_md_keeps_its_name(team, tmp_path):
    """A member's copy that renames or deletes collaboration.md (or adds other files) is refused."""
    import subprocess

    server, lap = team
    lap["asha"].rooms.create("launch", "correct horse")
    assert wait_for(lambda: joined(server, "asha", token("launch", "correct horse")), timeout=10)
    lap["ben"].rooms.join("launch", "correct horse")
    assert wait_for(lambda: lap["ben"].collab().startswith("# launch"), timeout=10)

    ben = lap["ben"].rooms.repo("launch")
    subprocess.run(["git", "-C", str(ben.path), "mv", "collaboration.md", "notes.md"], check=True)
    subprocess.run(["git", "-C", str(ben.path), "commit", "-qm", "rename", "--author", "b <b@x>"], check=True,
                   env={**__import__("os").environ, "GIT_COMMITTER_NAME": "b", "GIT_COMMITTER_EMAIL": "b@x"})
    bundle = ben.bundle([])
    asha = lap["asha"].rooms.repo("launch")
    with pytest.raises(Exception, match="collaboration.md"):
        asha.apply(bundle)
    assert asha.read().startswith("# launch") and not (asha.path / "notes.md").exists()

    # Deleted (or renamed) by hand on disk: put back, never synced as a deletion.
    (asha.path / "collaboration.md").rename(asha.path / "renamed.md")
    asha.commit_hand_edits()
    assert asha.read().startswith("# launch")


def _in_room(server, lap, room="launch", passkey="correct horse"):
    lap["asha"].rooms.create(room, passkey, responsibilities="Backend")
    assert wait_for(lambda: joined(server, "asha", token(room, passkey)), timeout=10)
    lap["ben"].rooms.join(room, passkey, responsibilities="Design")
    assert wait_for(lambda: lap["ben"].collab(room).startswith(f"# {room}"), timeout=10)
    assert wait_for(lambda: len(lap["asha"].rooms.repo(room).members()) == 2, timeout=10)


def test_leaving_keeps_only_a_read_only_snapshot_and_rejoining_starts_fresh(team):
    server, lap = team
    _in_room(server, lap)
    a, b = lap["asha"].rooms, lap["ben"].rooms
    a.save_collaboration("launch", lap["asha"].collab() + "- Before Ben left\n", None)
    assert wait_for(lambda: "Before Ben left" in lap["ben"].collab(), timeout=15)

    b.leave("launch")
    assert not (b.directory / "launch").exists()                       # the live copy is gone
    [snap] = b.snapshots("launch")
    assert "Before Ben left" in (snap / "collaboration.md").read_text() and not (snap / ".git").exists()
    assert all(not os.access(f, os.W_OK) for f in snap.rglob("*") if f.is_file())   # read-only
    previous = b.listing()["previous"][0]
    assert previous["snapshot"] == str(snap) and "Before Ben left" in previous["collaboration"]

    # The room goes on without him: nothing reaches his backup, and he can't write to it.
    assert wait_for(lambda: not joined(server, "ben", token("launch", "correct horse")), timeout=10)
    a.save_collaboration("launch", lap["asha"].collab() + "- After Ben left\n", None)
    a.send("launch", "Ben is gone")
    time.sleep(1.5)
    assert "After Ben left" not in b.describe("launch")["collaboration"] and b.messages("launch") == []
    for attempt in (lambda: b.save_collaboration("launch", "x", None), lambda: b.send("launch", "hi"),
                    lambda: b.set_responsibilities("launch", "x")):
        with pytest.raises(ValueError, match="left it"):
            attempt()
    assert not (b.directory / "launch").exists()

    # Joining again: a fresh copy from the members (everything since), the old backup kept as it was.
    b.join("launch", "correct horse")
    assert wait_for(lambda: "After Ben left" in lap["ben"].collab(), timeout=15)
    assert "Before Ben left" in (snap / "collaboration.md").read_text()
    assert "After Ben left" not in (snap / "collaboration.md").read_text()
    assert [r["room"] for r in b.listing()["current"]] == ["launch"] and b.listing()["previous"] == []


def test_a_different_room_with_the_same_id_never_gets_the_old_ones_data(team):
    server, lap = team
    _in_room(server, lap)
    lap["asha"].rooms.save_collaboration("launch", lap["asha"].collab() + "- Asha's secret plan\n", None)
    assert wait_for(lambda: "secret plan" in lap["ben"].collab(), timeout=15)
    lap["ben"].rooms.leave("launch")
    # Carol makes her own "launch" with another passkey (as before the server kept taken IDs); Ben joins hers.
    room_ids.path().unlink()
    lap["carol"].rooms.create("launch", "another passkey")
    assert wait_for(lambda: joined(server, "carol", token("launch", "another passkey")), timeout=10)
    lap["ben"].rooms.join("launch", "another passkey")
    assert wait_for(lambda: len(lap["carol"].rooms.repo("launch").members()) == 2, timeout=15)
    time.sleep(1)
    assert "secret plan" not in lap["ben"].collab() and "secret plan" not in lap["carol"].collab()
    assert lap["ben"].rooms.describe("launch")["owner"] == "carol@example.com"


def test_two_rooms_created_with_the_same_id_and_passkey_never_merge(team):
    server, lap = team
    lap["asha"].rooms.create("launch", "correct horse")
    lap["asha"].rooms.save_collaboration("launch", "# launch\n\n- Asha's room\n", None)
    lap["asha"].link.close()                                              # nobody online to say it exists
    room_ids.path().unlink()                                              # and a server without the list of IDs
    time.sleep(0.05)
    lap["ben"].rooms.create("launch", "correct horse")                    # so Ben can create "the same" room
    lap["ben"].rooms.save_collaboration("launch", "# launch\n\n- Ben's room\n", None)
    lap["asha"].link = ServerLink(lap["asha"].link.settings)
    lap["asha"].link.memory_repo_factory = lambda: lap["asha"].memory
    lap["asha"].link.take_rooms(lap["asha"].rooms)
    lap["asha"].link.connect()
    assert wait_for(lambda: lap["ben"].rooms.describe("launch")["duplicate_of"], timeout=15)
    assert lap["ben"].rooms.describe("launch")["duplicate_of"]["owner"] == "asha@example.com"   # his is the newer
    assert lap["asha"].rooms.describe("launch")["duplicate_of"] is None
    assert "Ben's room" not in lap["asha"].collab() and "Asha's room" not in lap["ben"].collab()


def test_room_ids_are_unique_on_the_server_even_with_everyone_offline(team):
    from rigsby_client.rooms import id_hash

    server, lap = team
    lap["asha"].rooms.create("launch", "correct horse")
    lap["asha"].link.close()                                              # nobody of hers online
    for passkey in ("correct horse", "another passkey"):
        with pytest.raises(ValueError, match="already taken on this server"):
            lap["carol"].rooms.create("launch", passkey)
    assert not (lap["carol"].rooms.directory / "launch").exists() and lap["carol"].rooms.all() == {}
    stored = room_ids.path().read_text()
    assert id_hash("launch") in stored and "launch" not in stored and "horse" not in stored   # only the hash
    lap["carol"].rooms.create("launch-2", "another passkey")              # another ID is fine


def test_an_ended_temporary_rooms_id_is_free_again(team):
    server, lap = team
    lap["asha"].rooms.create("standup", "correct horse", hours=0.0003)    # about a second
    with pytest.raises(ValueError, match="already taken"):
        lap["ben"].rooms.create("standup", "another passkey")
    from rigsby_client.rooms import id_hash
    assert wait_for(lambda: not room_ids.taken(id_hash("standup")), timeout=10)
    lap["ben"].rooms.create("standup", "another passkey")
    assert room_ids.forget_ended() == 0                                   # Ben's is permanent


def test_rooms_from_before_the_list_are_recorded_when_their_laptops_connect(team):
    from rigsby_client.rooms import id_hash

    server, lap = team
    lap["asha"].rooms.create("launch", "correct horse")
    room_ids.path().unlink()                                              # as on a server from before
    lap["asha"].rooms.announce()
    assert room_ids.taken(id_hash("launch"))
    with pytest.raises(ValueError, match="already taken"):
        lap["carol"].rooms.create("launch", "another passkey")


def test_an_older_server_without_the_list_still_lets_rooms_be_created(team, monkeypatch):
    server, lap = team
    real = lap["asha"].rooms._request

    def older(method, params, timeout=60):
        if method == "rooms.claim":
            raise RemoteError("unknown_method", "unknown method 'rooms.claim'")
        return real(method, params, timeout)

    monkeypatch.setattr(lap["asha"].rooms, "_request", older)
    lap["asha"].rooms.create("launch", "correct horse")
    assert "launch" in lap["asha"].rooms.all()


def test_a_request_runs_only_once_the_member_accepts_and_its_result_comes_back(team):
    server, lap = team
    _in_room(server, lap)
    a, b = lap["asha"].rooms, lap["ben"].rooms
    got = {"asha": [], "ben": []}
    for who in got:
        lap[who].rooms.on_message = lambda room, m, w=who: got[w].append(m)

    with pytest.raises(ValueError, match="for one member"):
        a.ask("launch", "everyone", "deploy")
    req = a.ask("launch", "ben", "Run the staging deploy")
    assert wait_for(lambda: [m["kind"] for m in got["ben"]] == ["request"], timeout=15)
    [incoming] = b.requests()["incoming"]
    assert incoming["status"] == "pending" and incoming["text"] == "Run the staging deploy"
    assert a.requests()["outgoing"][0]["status"] == "pending" and a.requests()["incoming"] == []
    with pytest.raises(ValueError, match="No request"):
        a.reply(req["id"][:8], "done")                                   # only the member it's for answers

    b.reply(req["id"][:8], "accepted")
    b.reply(req["id"][:8], "done", "Deployed build 42 to staging")
    assert wait_for(lambda: a.requests()["outgoing"][0]["status"] == "done", timeout=15)
    assert a.requests()["outgoing"][0]["reply"] == "Deployed build 42 to staging"
    assert wait_for(lambda: [m.get("status") for m in got["asha"]] == ["accepted", "done"], timeout=15)
    with pytest.raises(ValueError, match="already done"):
        b.reply(req["id"][:8], "declined")

    second = a.ask("launch", "ben", "Delete the prod database")
    assert wait_for(lambda: len(b.requests()["incoming"]) == 2, timeout=15)
    b.reply(second["id"], "declined", "No")
    assert wait_for(lambda: a.requests()["outgoing"][0]["status"] == "declined", timeout=15)
    read = server.profile("ben@example.com").laptops.request(crypto.key_id(KEYS["ben"]), "memory.read", {})
    assert f"asked you (request {second['id'][:8]})" in read["rooms"] and "(declined)" in read["rooms"]


def test_the_request_and_shortcut_commands(team, monkeypatch, capsys):
    import io

    from rigsby_client import cli, room_cli
    from rigsby_client.portal.server import PortalServer, RemoteBackend
    from rigsby_core.models.task import Task, TaskStatus

    server, lap = team
    _in_room(server, lap)
    portals = {}
    for who in ("asha", "ben", "carol"):
        portals[who] = PortalServer(None, port=0, backend=RemoteBackend(lap[who].link))
        portals[who].start()
    current = {"who": "asha"}
    monkeypatch.setattr(room_cli, "portal_url", lambda: portals[current["who"]].url)
    ran = []

    def fake_run(objective, source="cli", **_):
        ran.append((objective, source))
        task = Task(objective=objective, max_steps=5)
        task.finish(TaskStatus.COMPLETED, "Deployed to staging")
        return task

    monkeypatch.setattr(cli, "run_objective", fake_run)

    def rigsby(who, *argv, answer="y"):
        current["who"] = who
        monkeypatch.setattr("builtins.input", lambda prompt="": answer)
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        code = cli.main(list(argv))
        return code, capsys.readouterr().out

    code, out = rigsby("asha", "msg", "ben", "Lunch at 1?")                   # the shortcut finds the room
    assert code == 0 and "Sent to ben@example.com in launch" in out
    code, out = rigsby("carol", "msg", "ben", "hi")
    assert code == 1 and "not in a room with ben" in out
    code, out = rigsby("asha", "ask", "ben", "Run", "the", "staging", "deploy")
    assert code == 0 and "Nothing runs until they accept" in out
    assert wait_for(lambda: lap["ben"].rooms.requests()["incoming"], timeout=15)
    rid = lap["ben"].rooms.requests()["incoming"][0]["id"][:8]
    code, out = rigsby("ben", "room", "requests")
    assert code == 0 and rid in out and "pending" in out and f"rigsby room accept {rid}" in out

    code, out = rigsby("ben", "room", "accept", rid, answer="n")              # the gate: nothing runs
    assert code == 1 and ran == [] and lap["ben"].rooms.requests()["incoming"][0]["status"] == "pending"
    code, out = rigsby("ben", "room", "accept", rid)
    assert code == 0 and "Told asha: done" in out
    assert len(ran) == 1 and ran[0][1] == "room_request" and "asha <asha@example.com> asked" in ran[0][0]
    assert wait_for(lambda: lap["asha"].rooms.requests()["outgoing"][0]["status"] == "done", timeout=15)
    code, out = rigsby("asha", "room", "requests")
    assert "Deployed to staging" in out and "done" in out
    code, out = rigsby("ben", "room", "accept", rid)
    assert code == 1 and "already done" in out
    for p in portals.values():
        p.stop()
