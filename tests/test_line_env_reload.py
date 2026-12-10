"""Editing LINE_ALLOWED_* in ``$HERMES_HOME/.env`` takes effect without restarting the gateway or dashboard."""
from __future__ import annotations

import importlib
import os
import time
from unittest.mock import AsyncMock

import pytest

from tests.fork_plugins._plugin_loader import load_fork_plugin

_plugin = load_fork_plugin("platforms/line")
_line = _plugin.adapter
_overlay = importlib.import_module(_plugin.__name__ + ".env_overlay")
_KEYS = ("LINE_ALLOWED_USERS", "LINE_ALLOWED_GROUPS", "LINE_ALLOWED_ROOMS", "LINE_ALLOW_ALL_USERS")


@pytest.fixture
def home(tmp_path, monkeypatch):
    for k in _KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(_overlay, "env_path", lambda: tmp_path / ".env")
    monkeypatch.setattr(_overlay, "_sig", None)
    monkeypatch.setattr(_overlay, "_seen_in_file", set())
    yield tmp_path
    for k in _KEYS:
        os.environ.pop(k, None)


def _write(path, text):
    path.write_text(text, encoding="utf-8")
    st = path.stat()  # make sure the signature changes even within one mtime tick
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))


def test_sync_applies_and_removes_only_keys_it_saw(home, monkeypatch):
    monkeypatch.setenv("LINE_ALLOWED_ROOMS", "Rshell")  # set outside .env: must survive
    _write(home / ".env", "OTHER=1\nLINE_ALLOWED_USERS=Ua,Ub\nexport LINE_ALLOWED_GROUPS='Cx'\n")
    gen = _overlay.generation
    assert _overlay.sync() is True
    assert os.environ["LINE_ALLOWED_USERS"] == "Ua,Ub" and os.environ["LINE_ALLOWED_GROUPS"] == "Cx"
    assert _overlay.sync() is False and _overlay.generation == gen + 1  # unchanged file: no work
    _write(home / ".env", "OTHER=1\nLINE_ALLOWED_USERS=Ua\n")
    assert _overlay.sync() is True
    assert os.environ["LINE_ALLOWED_USERS"] == "Ua"
    assert "LINE_ALLOWED_GROUPS" not in os.environ
    assert os.environ["LINE_ALLOWED_ROOMS"] == "Rshell"


def test_adapter_drops_a_user_removed_from_env_file(home):
    from gateway.config import PlatformConfig
    _write(home / ".env", "LINE_ALLOWED_USERS=Ua,Ub\n")
    _overlay.sync()
    ad = _line.LineAdapter(PlatformConfig(enabled=True, extra={"channel_access_token": "tok",
                                                                "channel_secret": "sec"}))
    ad._whitelist = None
    ad.handle_message = AsyncMock()
    src = {"type": "user", "userId": "Ub"}
    assert ad._source_authorized(src) is True
    _write(home / ".env", "LINE_ALLOWED_USERS=Ua\n")
    assert ad._source_authorized(src) is False
    assert ad._source_authorized({"type": "user", "userId": "Ua"}) is True
