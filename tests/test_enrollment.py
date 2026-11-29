"""Signing devices in with an emailed code, against a real server with a fake mailer."""
import threading

import pytest
from websockets.sync.client import connect as ws_connect

from rigsby_core import crypto
from rigsby_core.enroll import EnrollError, device_side
from rigsby_client.server_link import ServerLink, ServerSettings
from rigsby_server import devices, profile
from rigsby_server.app import RigsbyServer
from rigsby_server.enrollment import RateLimiter
from rigsby_server.mail import MailError


class FakeMailer:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail
        self.arrived = threading.Event()

    def send_code(self, to, code, role, minutes):
        if self.fail:
            raise MailError("Resend said no")
        self.sent.append((to, code, role))
        self.arrived.set()


def start(mailer):
    return RigsbyServer("127.0.0.1", 0, mailer=mailer).start()


def sign_in(server, email, codes, role="laptop"):
    """Runs the device side; `codes` is a list of codes to type, or a callable given the mailer's code."""
    errors = []

    def ask(error):
        if error:
            errors.append(error)
        return codes.pop(0)

    ws = ws_connect(f"ws://127.0.0.1:{server.port}/ws/enroll")
    try:
        return device_side(ws, role=role, email=email, name="Test laptop", version="t", ask_code=ask), errors
    finally:
        ws.close()


class MailedCode(list):
    """Types whatever code the fake mailer sent (read lazily, after it was sent)."""

    def __init__(self, mailer, wrong=()):
        super().__init__(list(wrong) + ["mailed"])
        self.mailer = mailer

    def pop(self, i=0):
        value = super().pop(i)
        return self.mailer.sent[-1][1] if value == "mailed" else value


def test_an_allowed_email_signs_a_laptop_in_and_it_can_connect():
    profile.add("you@example.com")
    mailer = FakeMailer()
    server = start(mailer)
    key, errors = sign_in(server, "You@Example.com", MailedCode(mailer))
    assert errors == [] and mailer.sent[0][0] == "you@example.com" and mailer.sent[0][2] == "laptop"
    device = devices.find("laptop", crypto.key_id(key))
    assert device is not None and device.email == "you@example.com" and device.name == "Test laptop"
    link = ServerLink.open(ServerSettings(f"ws://127.0.0.1:{server.port}", crypto.b64(key), crypto.key_id(key), 0))
    assert link.request("status")["phone_paired"] is False
    link.close()
    lines = [f"{e['actor']} {e['text']}" for e in server.activity.since()]
    assert "Laptop signed in with an emailed code" in lines
    server.stop()


def test_wrong_codes_are_retried_then_refused():
    profile.add("you@example.com")
    mailer = FakeMailer()
    server = start(mailer)
    key, errors = sign_in(server, "you@example.com", MailedCode(mailer, wrong=["000000", "111111"]))
    assert key and errors == ["Wrong code (4 tries left).", "Wrong code (3 tries left)."]
    server.stop()

    server = start(FakeMailer())
    with pytest.raises(EnrollError) as e:
        sign_in(server, "you@example.com", ["000000"] * 5)
    assert e.value.code == "too_many_attempts"
    server.stop()


def test_an_unknown_email_gets_the_same_reply_but_no_mail_and_cannot_sign_in():
    profile.add("you@example.com")
    mailer = FakeMailer()
    server = start(mailer)
    with pytest.raises(EnrollError) as e:
        sign_in(server, "stranger@example.com", ["123456"] * 5)
    assert e.value.code == "too_many_attempts" and mailer.sent == []
    assert devices.load() == []
    server.stop()


def test_the_phone_signs_in_too_and_replaces_the_old_phone():
    profile.add("you@example.com")
    mailer = FakeMailer()
    server = start(mailer)
    first, _ = sign_in(server, "you@example.com", MailedCode(mailer), role="phone")
    server.enrollment.limiter = RateLimiter()   # skip the 30 s wait between codes
    second, _ = sign_in(server, "you@example.com", MailedCode(mailer), role="phone")
    assert devices.phone("you@example.com").key_id == crypto.key_id(second) != crypto.key_id(first)
    server.stop()


def test_mail_problems_are_reported():
    profile.add("you@example.com")
    for mailer, code in ((None, "mail_not_configured"), (FakeMailer(fail=True), "mail_failed")):
        server = start(mailer)
        with pytest.raises(EnrollError) as e:
            sign_in(server, "you@example.com", ["123456"])
        assert e.value.code == code
        server.stop()


def test_codes_are_rate_limited():
    now = [0.0]
    limiter = RateLimiter(clock=lambda: now[0])
    assert limiter.allow("a@x.io") is None
    assert "Wait" in limiter.allow("a@x.io")
    for _ in range(5):
        now[0] += 31
        assert limiter.allow("a@x.io") is None
    now[0] += 31
    assert "Too many" in limiter.allow("a@x.io")
    now[0] += 3600
    assert limiter.allow("a@x.io") is None


def test_resend_request(monkeypatch):
    import httpx

    from rigsby_server.mail import ResendMailer

    seen = {}

    def handler(request):
        seen["auth"] = request.headers["authorization"]
        seen["body"] = request.read().decode()
        return httpx.Response(200, json={"id": "x"})

    ResendMailer("re_test", transport=httpx.MockTransport(handler)).send_code("you@example.com", "123456", "phone", 10)
    import json
    body = json.loads(seen["body"])
    assert seen["auth"] == "Bearer re_test"
    assert body["from"] == "Rigsby <no-reply@rigsby.rahulbaradol.in>" and body["to"] == ["you@example.com"]
    assert "123456" in body["subject"] and "your phone" in body["text"]


def test_rigsby_setup_signs_in_to_another_server_and_keeps_it(monkeypatch, capsys):
    """`rigsby setup --server URL`: your own server instead of the built-in one, remembered after."""
    from rigsby_client import cli, daemon
    from rigsby_client.server_link import load_settings

    profile.add("you@example.com")
    mailer = FakeMailer()
    server = start(mailer)
    monkeypatch.delenv("RIGSBY_SERVER_URL", raising=False)
    monkeypatch.setattr(daemon, "running", lambda: None)

    def answer(prompt=""):
        if prompt.startswith("Code"):
            assert mailer.arrived.wait(5)
            return mailer.sent[-1][1]
        return "n" if "again" in prompt else "You"

    monkeypatch.setattr("builtins.input", answer)
    url = f"http://127.0.0.1:{server.port}"
    assert cli.main(["setup", "--server", url, "--email", "you@example.com"]) == 0
    out = capsys.readouterr().out
    assert f"Signing in to {url}" in out and "rigsby setup --server" in out
    assert load_settings().url == f"ws://127.0.0.1:{server.port}"
    # Again without --server: the same server, not the built-in one.
    assert cli.main(["setup"]) == 0 and f"on {url}" in capsys.readouterr().out
    server.stop()


def test_rigsby_setup_refuses_an_unencrypted_server_on_the_internet(capsys):
    from rigsby_client import cli

    assert cli.main(["setup", "--server", "http://rigsby.example.com"]) == 1
    assert "Use https://" in capsys.readouterr().out
