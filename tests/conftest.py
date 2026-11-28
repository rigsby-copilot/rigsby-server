import pytest


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("RIGSBY_HOME", str(tmp_path / "rigsby"))
    monkeypatch.setattr("time.sleep", lambda _s: None)
