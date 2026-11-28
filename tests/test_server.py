"""The Rigsby server end to end, in one process: a real server, a fake phone that speaks the
operator's WebSocket protocol (the Kotlin side implements the same frames), and a real laptop link."""

from __future__ import annotations

import json
import struct
import threading
import time

import pytest
from websockets.sync.client import connect as ws_connect

from rigsby_server.agent.orchestrator import Orchestrator
from rigsby_core.channel import RemoteError
from rigsby_core import crypto
from rigsby_core.connection import CommandError, OperatorUnreachable
from rigsby_core.phone import Phone
from rigsby_client.server_link import (RemotePhoneConnection, ServerLink, ServerSettings, ServerUnavailable, normalize_url, remote_run)
from rigsby_core.handshake import device_side
from rigsby_core.models.task import Task, TaskStatus
from rigsby_server import devices
from rigsby_server.app import RigsbyServer
from tests.fakes import ScriptedReasoner

PHONE_KEY = crypto.derive_key("7K2M-9QXR-4HTB")
LAPTOP_KEY = crypto.derive_key("ABCD-EFGH-JKMN")


class FakeOperator:
    """The phone's side: dial out, prove the key, answer sealed commands."""

    def __init__(self, url: str, key: bytes = PHONE_KEY, handler=None):
        self.ws = ws_connect(url + "/ws/phone", max_size=32 * 1024 * 1024)
        device_side(self.ws, "phone", key, "test-phone")
        self.key = key
        self.seen: list[tuple[str, dict]] = []
        self.handler = handler or self.default
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    @staticmethod
    def default(path, body):
        if path == "/device/info":
            return "json", {"manufacturer": "Google", "model": "Pixel", "accessibility_connected": True,
                            "screen": {"width": 1080, "height": 2400}}
        if path == "/screen/capture":
            return "binary", ({"width": 1080, "height": 2400, "timestamp_ms": 1}, b"PNG-BYTES")
        if path == "/app/launch":
            return "error", ("app_not_found", "No such app")
        return "json", {}

    def loop(self):
        try:
            for frame in self.ws:
                env = json.loads(frame)
                path = env["path"]
                body = json.loads(crypto.open_(self.key, crypto.unb64(env["nonce"]), crypto.unb64(env["ct"]),
                                               crypto.request_aad("POST", path, env["ts"])))
                self.seen.append((path, body))
                kind, data = self.handler(path, body)
                nonce = crypto.new_nonce()
                if kind == "binary":
                    meta, raw = data
                    meta = json.dumps({**meta, "request_id": body["request_id"]}).encode()
                    ct = crypto.seal(self.key, nonce, struct.pack(">I", len(meta)) + meta + raw,
                                     crypto.binary_response_aad(env["nonce"]))
                    rid = env["id"].encode()
                    self.ws.send(struct.pack(">H", len(rid)) + rid + nonce + ct)
                    continue
                if kind == "error":
                    response = {"request_id": body["request_id"], "success": False,
                                "error": {"code": data[0], "message": data[1]}}
                elif kind == "silent":
                    continue
                else:
                    response = {"request_id": body["request_id"], "success": True, "data": data, "error": None}
                ct = crypto.seal(self.key, nonce, json.dumps(response).encode(), crypto.response_aad(env["nonce"]))
                self.ws.send(json.dumps({"id": env["id"], "v": 1, "nonce": crypto.b64(nonce), "ct": crypto.b64(ct)}))
        except Exception:  # noqa: BLE001 - closed
            pass

    def close(self):
        self.ws.close()


class ScriptedUI:
    def __init__(self, approve=True, answer="the work account"):
        self.approve, self.answer = approve, answer
        self.infos, self.decisions, self.results, self.confirms, self.questions = [], [], [], [], []

    def info(self, message): self.infos.append(message)
    def decision(self, step, decision): self.decisions.append((step, decision))
    def result(self, step): self.results.append(step)

    def confirm(self, action, reasons):
        self.confirms.append((action, reasons))
        return self.approve

    def ask(self, question):
        self.questions.append(question)
        return self.answer


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("RIGSBY_HOME", str(tmp_path))
    devices.add("phone", PHONE_KEY, "test phone")
    devices.add("laptop", LAPTOP_KEY, "test laptop")
    return tmp_path


def start_server(**kwargs) -> RigsbyServer:
    return RigsbyServer("127.0.0.1", 0, **kwargs).start()


def url(server) -> str:
    return f"ws://127.0.0.1:{server.port}"


def laptop(server, key=LAPTOP_KEY) -> ServerLink:
    return ServerLink.open(ServerSettings(url(server), crypto.b64(key), crypto.key_id(key), 0))


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


# --- phone commands through the server ---------------------------------------------------------

def test_laptop_reaches_the_phone_through_the_server(home):
    server = start_server()
    operator = FakeOperator(url(server))
    assert wait_for(lambda: server.phone.connected)
    phone = Phone(RemotePhoneConnection(laptop(server)))

    phone.tap(10, 20)
    assert operator.seen[-1][0] == "/input/tap" and operator.seen[-1][1]["x"] == 10
    shot = phone.screenshot()
    assert shot.png == b"PNG-BYTES" and shot.width == 1080
    assert phone.device_info().model == "Pixel"
    with pytest.raises(CommandError) as e:
        phone.launch_app("com.nope")
    assert e.value.code == "app_not_found"
    server.stop()


def test_offline_phone_fails_at_once(home):
    server = start_server()
    phone = Phone(RemotePhoneConnection(laptop(server)))
    started = time.monotonic()
    with pytest.raises(OperatorUnreachable, match="not connected"):
        phone.tap(1, 1)
    assert time.monotonic() - started < 2
    server.stop()


def test_phone_timeout_is_per_request(home):
    server = start_server()
    FakeOperator(url(server), handler=lambda path, body: ("silent", None))
    assert wait_for(lambda: server.phone.connected)
    with pytest.raises(OperatorUnreachable, match="did not answer"):
        server.phone.call("/input/tap", {"x": 1, "y": 1}, timeout=0.3)
    server.stop()


def test_a_newer_phone_connection_replaces_the_old_one(home):
    server = start_server()
    first = FakeOperator(url(server))
    assert wait_for(lambda: server.phone.connected)
    second = FakeOperator(url(server))
    assert wait_for(lambda: not first.thread.is_alive())
    Phone(server.phone).tap(3, 4)
    assert second.seen and not any(p == "/input/tap" for p, _ in first.seen)
    server.stop()


def test_unknown_devices_are_refused(home):
    server = start_server()
    with pytest.raises(ServerUnavailable, match="refused"):
        laptop(server, key=crypto.derive_key("ZZZZ-ZZZZ-ZZZZ"))
    with pytest.raises(Exception):
        FakeOperator(url(server), key=LAPTOP_KEY)  # a laptop key cannot connect as the phone
    assert not server.phone.connected
    server.stop()


def test_health_endpoint(home):
    import httpx

    server = start_server()
    body = httpx.get(f"http://127.0.0.1:{server.port}/health").json()
    assert body == {"service": "rigsby-server", "phone_connected": False, "laptops": 0}
    assert httpx.get(f"http://127.0.0.1:{server.port}/nope").status_code == 404
    server.stop()


# --- runs ----------------------------------------------------------------------------------------

class PlumbingOrchestrator:
    """Exercises every UserInterface call over the channel."""

    def __init__(self, ui, cancel):
        self.ui, self.cancel = ui, cancel

    def run(self, objective, **kwargs):
        task = Task(objective=objective, max_steps=5, source=kwargs.get("source", "cli"))
        self.ui.info("Run log: /runs/20261128-120000")
        approved = self.ui.confirm("send the message", ["it goes to Ravi"])
        answer = self.ui.ask("Which account?")
        task.finish(TaskStatus.COMPLETED, f"approved={approved} answer={answer}")
        return task


def test_a_run_started_on_the_laptop_asks_the_laptop(home):
    server = start_server(make_orchestrator=lambda phone, ui, cancel, **kw: PlumbingOrchestrator(ui, cancel))
    ui = ScriptedUI(approve=True, answer="work")
    task = remote_run(laptop(server), "message Ravi", ui, source="voice")
    assert task.status == TaskStatus.COMPLETED and task.summary == "approved=True answer=work"
    assert ui.confirms == [("send the message", ["it goes to Ravi"])] and ui.questions == ["Which account?"]
    assert ui.infos == ["Run log: /runs/20261128-120000"]
    server.stop()


def test_a_laptop_can_hold_several_connections(home):
    """`rigsby start` keeps one open; `rigsby status` or `rigsby run` opens another with the same key.
    Neither knocks the other off, and a run's questions go to the connection that started it."""
    server = start_server(make_orchestrator=lambda phone, ui, cancel, **kw: PlumbingOrchestrator(ui, cancel))
    background = laptop(server)
    background.fallback_ui = ScriptedUI(approve=False, answer="from the background")
    command = laptop(server)
    ui = ScriptedUI(approve=True, answer="work")
    task = remote_run(command, "message Ravi", ui)
    assert task.summary == "approved=True answer=work" and ui.confirms
    assert background.connected and command.connected
    command.close()
    assert wait_for(lambda: len(server.laptops._of(crypto.key_id(LAPTOP_KEY))) == 1)
    assert background.connected and background.request("status")["laptops"] == [crypto.key_id(LAPTOP_KEY)]
    server.stop()


def test_one_run_at_a_time(home):
    gate = threading.Event()

    class Slow:
        def run(self, objective, **kwargs):
            gate.wait(5)
            task = Task(objective=objective, max_steps=1)
            task.finish(TaskStatus.COMPLETED, "done")
            return task

    server = start_server(make_orchestrator=lambda *a, **kw: Slow())
    link = laptop(server)
    first = link.request("run.start", {"objective": "one"})
    with pytest.raises(RemoteError, match="already working"):
        link.request("run.start", {"objective": "two"})
    gate.set()
    assert wait_for(lambda: link.request("run.status", {"run_id": first["run_id"]})["state"] == "finished")
    server.stop()


def test_stop_from_the_laptop_cancels_the_run(home):
    class Waits:
        def __init__(self, cancel):
            self.cancel = cancel

        def run(self, objective, **kwargs):
            task = Task(objective=objective, max_steps=1)
            task.finish(TaskStatus.CANCELLED if self.cancel.wait(5) else TaskStatus.COMPLETED, "stopped")
            return task

    server = start_server(make_orchestrator=lambda phone, ui, cancel, **kw: Waits(cancel))
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    task = remote_run(laptop(server), "something long", ScriptedUI(), cancel=cancel)
    assert task.status == TaskStatus.CANCELLED
    server.stop()


def test_an_approval_survives_a_laptop_reconnect(home):
    server = start_server(make_orchestrator=lambda phone, ui, cancel, **kw: PlumbingOrchestrator(ui, cancel))
    first = laptop(server)
    started = first.request("run.start", {"objective": "message Ravi"})
    assert wait_for(lambda: server.laptops.connected())
    first.close()  # the laptop drops while the approval is open
    second = laptop(server)
    second.fallback_ui = ScriptedUI(approve=False, answer="personal")
    assert wait_for(lambda: second.request("run.status", {"run_id": started["run_id"]})["state"] == "finished", 10)
    task = second.request("run.status", {"run_id": started["run_id"]})["task"]
    assert task["summary"] == "approved=False answer=personal"
    server.stop()


def test_lock_my_phone_from_the_laptop_reaches_the_phone(home):
    """The user's example, minus Claude: the laptop sends the command, the server tells the phone."""
    def make(phone, ui, cancel, **kw):
        return Orchestrator(phone, ScriptedReasoner([]), ui, cancel_event=cancel)

    server = start_server(make_orchestrator=make)
    operator = FakeOperator(url(server))
    assert wait_for(lambda: server.phone.connected)
    task = remote_run(laptop(server), "lock my phone", ScriptedUI())
    assert task.status == TaskStatus.COMPLETED, task.summary
    assert "/device/lock" in [p for p, _ in operator.seen]
    server.stop()


def test_a_run_fails_cleanly_when_the_phone_is_offline(home):
    def make(phone, ui, cancel, **kw):
        return Orchestrator(phone, ScriptedReasoner([]), ui, cancel_event=cancel)

    server = start_server(make_orchestrator=make)
    task = remote_run(laptop(server), "lock my phone", ScriptedUI())
    assert task.status == TaskStatus.FAILED and "not connected" in task.summary
    server.stop()


def test_normalize_url():
    assert normalize_url("https://rigsby.example.com/") == "wss://rigsby.example.com"
    assert normalize_url("http://192.168.1.5:8770") == "ws://192.168.1.5:8770"
    assert normalize_url("192.168.1.5:8770") == "ws://192.168.1.5:8770"
    assert normalize_url("wss://r.example.com/ws/laptop") == "wss://r.example.com"
    assert normalize_url("wss://") == "wss:"  # rejected later, when connecting, not mistaken for a host


# --- the public activity log ---------------------------------------------------------------------

def _decision(action, summary=""):
    return {"screen_summary": summary, "progress": "SECRET-PROGRESS", "action": action, "sensitive": False,
            "see_screen_next": False}


def test_activity_log_shows_what_happened_and_nothing_personal(home):
    import httpx

    secrets = ["SECRET-OBJECTIVE", "hunter2-SECRET", "com.secret.bank", "SECRET-SUMMARY", "SECRET-SCREEN",
               "SECRET-PROGRESS", "SECRET-ANSWER", crypto.key_id(PHONE_KEY), crypto.key_id(LAPTOP_KEY),
               "127.0.0.1", "Pixel", "Google", "SECRET-BANK"]

    def make(phone, ui, cancel, **kw):
        return Orchestrator(phone, ScriptedReasoner([
            _decision({"type": "launch_app", "app": "com.secret.bank"}, "SECRET-SCREEN"),
            _decision({"type": "type_text", "text": "hunter2-SECRET"}),
            _decision({"type": "done", "summary": "SECRET-SUMMARY"}),
        ]), ui, cancel_event=cancel)

    import io

    from PIL import Image

    png = io.BytesIO()
    Image.new("RGB", (1, 1)).save(png, "PNG")

    def handler(path, body):
        if path == "/screen/capture":
            return "binary", ({"width": 1080, "height": 2400, "timestamp_ms": 1}, png.getvalue())
        if path == "/app/list":
            return "json", {"apps": [{"package": "com.secret.bank", "label": "SECRET-BANK"}]}
        if path == "/ui/tree":
            return "json", {"package": "com.secret.bank", "nodes": []}
        return FakeOperator.default(path, body)

    server = start_server(make_orchestrator=make)
    operator = FakeOperator(url(server), handler=handler)
    assert wait_for(lambda: server.phone.connected)
    link = laptop(server)
    task = remote_run(link, "SECRET-OBJECTIVE: open my bank", ScriptedUI(answer="SECRET-ANSWER"), source="voice")
    assert task.steps, task.summary
    RemotePhoneConnection(link).call("/device/lock")
    with pytest.raises(Exception):
        FakeOperator(url(server), key=crypto.derive_key("WRNG-WRNG-WRNG"))

    body = httpx.get(f"http://127.0.0.1:{server.port}/activity.json").json()
    lines = [f"{e['actor']} {e['text']}" for e in body["events"]]
    raw = json.dumps(body)
    for secret in secrets:
        assert secret not in raw, secret
    for expected in ["Phone connected", "Laptop connected", "Laptop started a run by voice",
                     "Rigsby started working on a request, using Claude", "Claude chose the next step: open an app",
                     "Rigsby asked the phone to open an app (it failed)", "Claude chose the next step: type text",
                     "Rigsby asked the phone to type text", "Claude chose the next step: finish",
                     "Laptop asked the phone to lock", "Server refused a phone connection (failed authentication)"]:
        assert expected in lines, "\n".join(lines)
    assert any(line.startswith("Rigsby run finished after 3 steps") for line in lines), lines
    assert body["phone_connected"] is True and body["laptops"] == 1 and body["running"] is False

    # Polling picks up only what is new.
    last = body["events"][-1]["seq"]
    assert httpx.get(f"http://127.0.0.1:{server.port}/activity.json?after={last}").json()["events"] == []
    operator.close()
    server.stop()


def test_activity_falls_back_to_generic_words():
    from rigsby_server.activity import Activity

    a = Activity()
    a.phone_command("Laptop", "/something/new?x=SECRET", ok=True)
    a.decision("some_new_action")
    a.laptop_request("status")          # polling is not logged
    a.laptop_request("run.start", {"source": "SECRET", "objective": "SECRET"})
    texts = [e["text"] for e in a.since()]
    assert texts == ["asked the phone to run a command", "chose the next step: act", "started a run"]


def test_activity_folds_repeats_into_a_count():
    from rigsby_server.activity import Activity

    a = Activity()
    a.phone_command("Rigsby", "/ui/tree", ok=True)
    first = a.since()[-1]["seq"]
    a.phone_command("Rigsby", "/ui/tree", ok=True)
    a.phone_command("Rigsby", "/ui/tree", ok=True)
    events = a.since()
    assert len(events) == 1 and events[0]["count"] == 3
    assert [e["count"] for e in a.since(first)] == [3]   # a poller sees the updated line
