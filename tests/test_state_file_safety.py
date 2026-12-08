"""A failed read of a state file must never be followed by a write that erases it."""
from __future__ import annotations

import builtins
import json

import pytest

from amv_gn_bridge import engine


@pytest.fixture()
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "CONFIG_DIR", str(tmp_path))
    for attr, name in (("CONFIG_PATH", "accounts.json"), ("LOGIN_STATE_PATH", "account_state.json"),
                       ("ACCOUNT_META_PATH", "account_meta.json")):
        monkeypatch.setattr(engine, attr, str(tmp_path / name))
    monkeypatch.setattr(engine.time, "sleep", lambda *_: None)
    return tmp_path


def test_transient_read_error_is_retried(paths, monkeypatch):
    (paths / "account_meta.json").write_text(json.dumps({"1": {"identity": "a"}, "2": {"identity": "b"}}), encoding="utf-8")
    real, left = builtins.open, {"n": 2}

    def flaky(path, mode="r", *a, **k):
        if mode == "r" and str(path).endswith("account_meta.json") and left["n"] > 0:
            left["n"] -= 1
            raise OSError(22, "Invalid argument")
        return real(path, mode, *a, **k)

    monkeypatch.setattr(builtins, "open", flaky)
    engine._write_account_meta(3, {"identity": "c"})
    monkeypatch.undo()
    assert left["n"] == 0
    assert set(json.loads((paths / "account_meta.json").read_text(encoding="utf-8"))) == {"1", "2", "3"}


@pytest.mark.parametrize("name,write", [
    ("account_meta.json", lambda: engine._write_account_meta(3, {"identity": "c"})),
    ("account_state.json", lambda: engine._write_login_state(3, "ok")),
])
def test_unreadable_file_is_not_overwritten(paths, capsys, name, write):
    (paths / name).write_text("{broken", encoding="utf-8")
    write()
    assert (paths / name).read_text(encoding="utf-8") == "{broken"
    assert "AMU_ERR_STATE_FILE" in capsys.readouterr().err


def test_unreadable_accounts_file_stops_instead_of_resetting(paths):
    (paths / "accounts.json").write_text("[broken", encoding="utf-8")
    with pytest.raises(engine.StateFileError):
        engine._load_accounts()
    assert (paths / "accounts.json").read_text(encoding="utf-8") == "[broken"
