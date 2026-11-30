"""`rigsby-server update` (updater.py)."""
import pytest

from rigsby_server import updater as up
from rigsby_server.cli import build_parser

RECEIPT = '[tool]\nrequirements = [{ name = "rigsby-server", extras = ["voice", "whisper"], specifier = "==0.3.2" }]\n'


@pytest.fixture
def world(monkeypatch, tmp_path):
    """A uv tool install whose `uv` sets the version to w.new."""
    class W:
        ran, version, new, folder, text, fail = [], "0.3.2", "0.3.9", None, RECEIPT, False
    w = W()
    w.ran = []

    def run(cmd):
        w.ran.append(cmd)
        if w.fail:
            raise up.UpdateError("failed")
        if cmd[0] == "uv":
            w.version = w.new
    monkeypatch.setattr(up, "find_uv", lambda: "uv")
    monkeypatch.setattr(up, "run", run)
    monkeypatch.setattr(up, "versions", lambda: {"rigsby-server": w.version})
    monkeypatch.setattr(up, "checkout", lambda: w.folder)
    monkeypatch.setattr(up, "receipt", lambda: w.text)
    monkeypatch.setattr(up, "latest", lambda: "0.3.9")
    return w


def update(*argv):
    args = build_parser().parse_args(["update", *argv])
    return args.func(args)


def test_not_a_uv_install_is_left_alone(world, capsys):
    world.text = None
    assert update() == 1 and world.ran == [] and "pip install -U rigsby-server" in capsys.readouterr().out


def test_a_pinned_install_is_explained(world, capsys):
    world.new = "0.3.2"
    assert update() == 0
    assert 'uv tool install --force "rigsby-server[voice,whisper]"' in capsys.readouterr().out


def test_up_to_date(world, capsys, monkeypatch):
    world.new = "0.3.2"
    monkeypatch.setattr(up, "latest", lambda: "0.3.2")
    assert update() == 0 and "--force" not in capsys.readouterr().out


def test_versions_compare_as_numbers():
    assert up.newer("0.3.10", "0.3.9") and not up.newer("0.3.9", "0.3.10") and not up.newer("0.4.0rc1", "0.3.0")


def test_requirement_without_extras():
    assert up.requirement('requirements = [{ name = "rigsby-server" }]') == "rigsby-server"


RESTART = ["sudo", "systemctl", "restart", "rigsby-server"]


def test_from_pypi_upgrades_and_says_to_restart(world, capsys):
    assert update() == 0
    assert [c[:4] for c in world.ran] == [["uv", "tool", "upgrade", "rigsby-server"]]
    assert "sudo systemctl restart" in capsys.readouterr().out


def test_restart_only_when_asked(world):
    assert update("--restart") == 0 and world.ran[-1] == RESTART


def test_restart_does_not_follow_a_failed_update(world):
    world.fail = True
    assert update("--restart") == 1 and RESTART not in world.ran


def test_a_checkout_is_pulled_and_installed_again(world, monkeypatch, tmp_path, capsys):
    heads = iter(["a" * 40, "b" * 40, "b" * 40])
    monkeypatch.setattr(up, "_head", lambda folder: next(heads))
    world.folder = tmp_path
    assert update() == 0
    assert world.ran == [["git", "-C", str(tmp_path), "pull", "--ff-only"],
                         ["uv", "tool", "install", "--force", "--editable", str(tmp_path)]]
    assert "aaaaaaa -> bbbbbbb" in capsys.readouterr().out


def test_a_failed_pull_installs_nothing(world, monkeypatch, tmp_path):
    monkeypatch.setattr(up, "_head", lambda folder: "a" * 40)
    world.folder, world.fail = tmp_path, True
    assert update() == 1 and len(world.ran) == 1


def test_a_folder_that_isnt_git_is_left_alone(world, monkeypatch, tmp_path):
    monkeypatch.setattr(up, "_head", lambda folder: "")
    world.folder = tmp_path
    assert update() == 1 and world.ran == []
