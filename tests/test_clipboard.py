"""The shared clipboard end to end: a real server, two laptop links and a fake phone. The laptops'
clipboard writer is replaced, so the tests never touch the real clipboard."""

import json

import pytest

from rigsby_core import crypto
from rigsby_client import clipboard
from rigsby_server import devices
from tests.test_server import LAPTOP_KEY, FakeOperator, home, laptop, start_server, url, wait_for  # noqa: F401

OTHER_KEY = crypto.derive_key("GHJK-MNPQ-RSTV")


@pytest.fixture()
def received(home, monkeypatch):  # noqa: F811
    devices.add("laptop", OTHER_KEY, "office mac")
    got: list[str] = []
    monkeypatch.setattr(clipboard, "write", got.append)
    return got


class Phone(FakeOperator):
    def __init__(self, server, outbox=None):
        self.clip: list[dict] = []
        self.sent: list[dict] = []
        self.outbox = outbox
        super().__init__(url(server), handler=self.handle)

    def handle(self, path, body):
        if path == "/clipboard/set":
            self.clip.append(body)
        elif path == "/clipboard/outbox":
            return "json", {"text": self.outbox}
        elif path == "/clipboard/sent":
            self.sent.append(body)
        return "json", {}

    def nudge(self):
        self.ws.send(json.dumps({"type": "event", "name": "clipboard"}))


def test_a_laptop_broadcasts_to_the_other_laptop_and_the_phone(received):
    server = start_server()
    phone = Phone(server)
    me, other = laptop(server), laptop(server, key=OTHER_KEY)
    assert wait_for(lambda: server.phone.connected)
    result = clipboard.send(me, "the wifi password is on the fridge")
    assert sorted(result["to"]) == ["office mac", "test phone"] and result["delivered"] == 2
    assert wait_for(lambda: received == ["the wifi password is on the fridge"])  # once: not back to the sender
    assert [(c["text"], c["from"]) for c in phone.clip] == [("the wifi password is on the fridge", "test laptop")]
    other.close(); me.close(); server.stop()


def test_the_phone_sends_to_the_laptops_and_hears_where_it_went(received):
    server = start_server()
    phone = Phone(server, outbox="OTP 482913")
    me, other = laptop(server), laptop(server, key=OTHER_KEY)
    assert wait_for(lambda: server.phone.connected)
    phone.nudge()
    assert wait_for(lambda: len(received) == 2) and received == ["OTP 482913", "OTP 482913"]
    assert wait_for(lambda: phone.sent) and sorted(phone.sent[0]["to"]) == ["office mac", "test laptop"]
    assert phone.clip == []  # not back to the phone
    log = json.dumps(server.activity.since(0))
    assert "shared its clipboard" in log and "482913" not in log   # the public log never has the text
    other.close(); me.close(); server.stop()


def test_nobody_else_online_means_nothing_sent(received):
    server = start_server()
    me = laptop(server)
    assert clipboard.send(me, "hello") == {"delivered": 0, "to": []}
    assert "No other device is online" in clipboard.sent_message({"to": []})
    me.close(); server.stop()


def test_empty_or_too_large_is_refused(received):
    server = start_server()
    me = laptop(server)
    with pytest.raises(ValueError):
        clipboard.send(me, "   ")
    with pytest.raises(ValueError):
        clipboard.send(me, "x" * (clipboard.MAX_CHARS + 1))
    with pytest.raises(Exception) as e:   # the server checks too
        me.request("clip.send", {"text": "x" * (clipboard.MAX_CHARS + 1)})
    assert "100,000" in str(e.value)
    me.close(); server.stop()


def test_the_phone_with_an_empty_outbox_is_told_so(received):
    server = start_server()
    phone = Phone(server, outbox=None)
    assert wait_for(lambda: server.phone.connected)
    phone.nudge()
    assert wait_for(lambda: phone.sent) and phone.sent[0]["to"] == [] and "empty" in phone.sent[0]["error"]
    server.stop()


def test_the_shortcut_is_ctrl_c_but_not_in_a_terminal():
    from rigsby_client.voice.hotkey import COMMAND, CONTROL, OPTION, SHIFT, is_clip_shortcut

    assert is_clip_shortcut(8, CONTROL, "com.apple.Safari")
    assert is_clip_shortcut(8, CONTROL)
    assert not is_clip_shortcut(8, COMMAND, "com.apple.Safari")          # ⌘C is copying
    assert not is_clip_shortcut(8, CONTROL | OPTION)
    assert not is_clip_shortcut(8, CONTROL | SHIFT)
    assert not is_clip_shortcut(9, CONTROL)
    assert not is_clip_shortcut(8, CONTROL, "com.apple.Terminal")         # stops the running command there
    assert not is_clip_shortcut(8, CONTROL, "com.googlecode.iterm2")
    assert not is_clip_shortcut(8, CONTROL, "com.microsoft.VSCode")
