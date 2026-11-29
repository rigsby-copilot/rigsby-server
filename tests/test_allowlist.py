"""The allowlist switch: off lets any email sign in; on again signs out whoever isn't listed."""

import pytest

from rigsby_core import crypto
from rigsby_core.channel import RemoteError
from rigsby_client import account
from rigsby_server import devices, profile
from tests.test_enrollment import FakeMailer, MailedCode, sign_in, start
from tests.test_profiles import ASHA, ASHA_LAPTOP, BEN_PHONE, home, link  # noqa: F401 - fixture
from tests.test_server import FakeOperator, start_server, url, wait_for

CAROL = "carol@example.com"
CAROL_LAPTOP = crypto.derive_key("KMNP-QRST-VWXY")


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    notes = []
    monkeypatch.setattr(account, "notify", lambda title, message: notes.append(message))
    return notes


def test_the_switch_decides_who_may_sign_in(home):
    assert profile.enabled() and profile.allowed(ASHA) and not profile.allowed(CAROL)
    profile.set_enabled(False)
    assert profile.allowed(CAROL) and not profile.allowed("")
    assert profile.emails() == [ASHA, "ben@example.com"]       # the list itself is kept
    profile.set_enabled(True)
    assert not profile.allowed(CAROL)
    profile.add("dan@example.com")
    assert profile.enabled()                                    # adding keeps the switch as it is


def test_with_the_allowlist_off_anyone_gets_a_code(home):
    profile.set_enabled(False)
    mailer = FakeMailer()
    server = start(mailer)
    key, errors = sign_in(server, CAROL, MailedCode(mailer))
    assert errors == [] and devices.find("laptop", crypto.key_id(key)).email == CAROL
    server.stop()


def test_turning_it_on_signs_out_the_unlisted_and_keeps_the_rest(home, quiet):
    profile.set_enabled(False)
    devices.add("laptop", CAROL_LAPTOP, "carol mac", email=CAROL)
    devices.add("phone", BEN_PHONE, "carol pixel", email=CAROL)
    server = start_server()
    carol, asha = link(server, CAROL_LAPTOP), link(server, ASHA_LAPTOP)
    signed_out = []
    carol.on_signed_out = lambda: signed_out.append(True)
    phone_paths = []
    FakeOperator(url(server), key=BEN_PHONE, handler=lambda path, body: phone_paths.append(path) or ("json", {}))
    assert wait_for(lambda: server.profile(CAROL).phone.connected)
    assert carol.request("status")["profile"] == CAROL           # fine while the allowlist is off

    profile.set_enabled(True)
    with pytest.raises(RemoteError) as e:
        carol.request("status")                                  # refused right away
    assert e.value.kind == "not_allowed"
    assert server.enforce_allowlist() == 2                       # her laptop and her phone
    assert wait_for(lambda: signed_out == [True])
    assert "allowlist" in quiet[0] and "stay on it" in quiet[0]
    assert "/account/signed_out" in phone_paths
    assert devices.find("laptop", crypto.key_id(CAROL_LAPTOP)) is None
    assert devices.find("phone", crypto.key_id(BEN_PHONE)) is None
    assert wait_for(lambda: not server.profile(CAROL).laptops.connected() and not server.profile(CAROL).phone.connected)
    assert not carol.auto_reconnect                              # it stops trying
    # Asha is on the list: untouched.
    assert asha.request("status")["profile"] == ASHA
    assert devices.find("laptop", crypto.key_id(ASHA_LAPTOP)) is not None
    asha.close(); carol.close(); server.stop()


def test_a_device_offline_at_the_time_is_signed_out_when_it_connects(home, quiet):
    devices.add("laptop", CAROL_LAPTOP, "carol mac", email=CAROL)   # signed in while it was off; now on
    server = start_server()
    signed_out = []
    carol = link(server, CAROL_LAPTOP)
    carol.on_signed_out = lambda: signed_out.append(True)
    assert wait_for(lambda: signed_out == [True])
    assert devices.find("laptop", crypto.key_id(CAROL_LAPTOP)) is None
    carol.close(); server.stop()


def test_the_cli_lists_who_will_be_signed_out_and_asks(home, capsys, monkeypatch):
    from rigsby_server import cli

    profile.set_enabled(False)
    devices.add("laptop", CAROL_LAPTOP, "carol mac", email=CAROL)
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    assert cli.main(["allowlist", "on"]) == 1 and not profile.enabled()
    out = capsys.readouterr().out
    assert "carol mac" in out and CAROL in out and "Left off" in out
    assert cli.main(["allowlist", "on", "--yes"]) == 0 and profile.enabled()
    assert cli.main(["allowlist", "off"]) == 0 and not profile.enabled()
    assert cli.main(["allowlist"]) == 0 and "would be signed out" in capsys.readouterr().out
