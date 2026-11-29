"""Rooms end to end: a real server, profiles Asha and Ben (and Carol, who isn't in the room), each laptop
with real git repositories for its memory and rooms. The server stores nothing about rooms."""

import json
import time

import pytest

from rigsby_core import crypto
from rigsby_core.channel import RemoteError
from rigsby_client.memory_repo import MemoryRepo
from rigsby_client.rooms import Rooms, token
from rigsby_client.server_link import ServerLink, ServerSettings
from rigsby_server import devices, profile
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
    assert not list((server.profile("asha@example.com").run_root.parent).glob("*room*"))     # nothing stored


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
    code, out = rigsby("ben", "edit", "launch", "--file", "-", stdin="# launch\n\n- Ship on Friday\n")
    assert code == 0 and "Saved" in out
    assert wait_for(lambda: "Ship on Friday" in lap["asha"].collab(), timeout=15)
    code, out = rigsby("asha", "me", "launch", "Backend", "and", "the", "API")
    assert code == 0
    code, out = rigsby("asha", "show", "launch")
    assert "You <" in out and "Backend and the API" in out and "Ship on Friday" in out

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
