"""The 7-day authorization audit log (every channel), request before/after diffs, and the dashboard's
/audit, /requests, /pending and undo-ignore endpoints."""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
import time
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.fork_plugins._plugin_loader import load_fork_plugin

_pkg = load_fork_plugin("platforms/line")
_store_mod = sys.modules[_pkg.adapter.WhitelistStore.__module__]
_authz = importlib.import_module(_pkg.__name__ + ".authz_requests")
WhitelistStore = _store_mod.WhitelistStore
FileState = _store_mod.FileState


class _Cfg:
    def __init__(self, line=None):
        self.data = {"platforms": {"line": line or {}}}

    def loader(self):
        return json.loads(json.dumps(self.data))

    def writer(self, key, value):
        self.data["platforms"]["line"][key] = value


def _store(tmp_path, line=None):
    cfg = _Cfg(line)
    return WhitelistStore(loader=cfg.loader, writer=cfg.writer,
                          state=FileState(tmp_path / "line_whitelist_state.json")), cfg


def _texts(store):
    return [(r["text"], r["channel"]) for r in store.list_audit()]


# ---------------------------------------------------------------------------
# store audit log
# ---------------------------------------------------------------------------
def test_direct_changes_are_logged_with_their_channel(tmp_path):
    store, _ = _store(tmp_path, {"admins": ["Uboss"]})
    with store.acting("web", "dashboard"):
        store.add("group", "Cg", added_by="dashboard", name="家族群")
    with store.acting("telegram", "42"):
        store.add_chat_members("group", "Cg", ["Ua"], names={"Ua": "阿姨"})
    store.mark_chat_left("group", "Cg")  # a LINE event: no acting block
    texts = _texts(store)
    assert texts[0] == ("機器人被移出群組 家族群，已移出白名單（保留原設定）", "system")
    assert texts[1] == ("家族群 改為只限指定成員，加入成員 阿姨", "telegram")
    assert texts[2] == ("加入群組白名單：家族群", "web")


def test_nested_calls_are_one_entry_and_reapproval_says_so(tmp_path):
    store, _ = _store(tmp_path)
    store.record_attempt("Cg", source_type="group", name="讀書會")
    with store.acting("web", "dashboard"):
        store.approve_pending("Cg")
    assert _texts(store) == [("核准群組 讀書會", "web")]
    store.mark_chat_left("group", "Cg")
    with store.acting("web", "dashboard"):
        store.add("group", "Cg", added_by="dashboard")
    assert _texts(store)[0][0] == "重新核准群組 讀書會（恢復原本的成員設定）"


def test_noops_are_not_logged(tmp_path):
    store, _ = _store(tmp_path, {"whitelist": {"groups": ["Cg"]}})
    with store.acting("web", "dashboard"):
        store.open_chat("group", "Cg")  # already "all"
        store.remove("group", "Cnope")
        store.add("group", "Cg", added_by="x")  # already listed
    assert store.list_audit() == []


def test_quiet_while_applying_a_request(tmp_path):
    store, _ = _store(tmp_path, {"admins": ["Uboss"]})
    req = store.create_request({"action": "grant_chat", "scope": "group", "chat_id": "Cg", "origin": "group_command"})
    done, _msg = _authz.decide(store, req["id"], True, actor="Uboss", channel="web")
    assert done and store.is_allowed("group", "Cg")
    assert store.list_audit() == []  # the request row is the record
    assert store.get_request(req["id"])["status"] == "approved"


def test_settings_admins_and_channels(tmp_path):
    store, _ = _store(tmp_path, {"admins": ["Uboss"]})
    with store.acting("web", "dashboard"):
        store.set_setting("approval_channels", {"line": True, "telegram": False, "discord": True})
        store.set_admins(["Uboss", "Unew"])
    texts = [t for t, _ in _texts(store)]
    assert "可確認授權的平台：Telegram 關閉" in texts
    assert any(t.startswith("LINE 管理員：新增 ") for t in texts)


def test_entries_older_than_a_week_are_dropped(tmp_path):
    store, _ = _store(tmp_path)
    store._state_update("authz_audit", lambda t: t.update(
        {"old": {"at": time.time() - 8 * 86400, "text": "old", "channel": "web"}}))
    assert store.list_audit() == []
    with store.acting("web", "d"):
        store.ignore_pending("Ux")
    assert "old" not in store._state_get("authz_audit")


def test_undo_ignore_puts_the_source_back_in_pending(tmp_path):
    store, _ = _store(tmp_path)
    store.record_attempt("Ux", source_type="dm", name="陳怡君")
    store.ignore_pending("Ux")
    assert store.list_pending() == []
    assert store.unignore("Ux", back_to_pending=True)
    assert [p["id"] for p in store.list_pending()] == ["Ux"]
    assert [t for t, _ in _texts(store)][:2] == ["取消忽略 陳怡君", "忽略私訊 陳怡君"]


# ---------------------------------------------------------------------------
# before / after for request cards
# ---------------------------------------------------------------------------
def test_diff_for_member_changes(tmp_path):
    store, _ = _store(tmp_path, {"whitelist": {"groups": ["Cg"]}})
    store.add_chat_members("group", "Cg", ["Ua"], names={"Ua": "Amy"})
    req = {"action": "revoke_members", "scope": "group", "chat_id": "Cg", "user_ids": ["Ua"], "origin": "group_command"}
    diff = _authz.change_diff(store, req)
    assert diff["before"] == "只限指定成員 1 位：Amy"
    assert diff["after"] == "只限指定成員：（空，只剩管理員）"
    assert "名單會變空" in diff["warning"]
    grant = {"action": "grant_members", "scope": "group", "chat_id": "Cg", "user_ids": ["Ub"], "names": {"Ub": "Bob"}}
    assert _authz.change_diff(store, grant)["after"] == "只限指定成員 2 位：Amy、Bob"


def test_diff_flags_agent_tool(tmp_path):
    store, _ = _store(tmp_path)
    diff = _authz.change_diff(store, {"action": "add", "scope": "dm", "chat_id": "Ux", "origin": "agent_tool"})
    assert (diff["before"], diff["after"]) == ("沒有私訊權限", "可以私訊")
    assert "助理" in diff["warning"]


# ---------------------------------------------------------------------------
# dashboard endpoints
# ---------------------------------------------------------------------------
@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = _Cfg({"whitelist": {"groups": ["Cg"]}, "admins": ["Uboss"], "meta": {"groups": {"Cg": {"name": "家族群"}}}})
    state = FileState(tmp_path / "line_whitelist_state.json")
    mod = types.ModuleType("hermes_plugins.platforms__line.whitelist_store")
    mod.WhitelistStore = lambda *a, **k: WhitelistStore(loader=cfg.loader, writer=cfg.writer, state=state)
    mod.WhitelistError = _store_mod.WhitelistError
    mod._AUDIT_CTX = _store_mod._AUDIT_CTX
    for name in [n for n in sys.modules if n.startswith("hermes_plugins.platforms__line") and n.endswith(".whitelist_store")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "hermes_plugins.platforms__line.whitelist_store", mod)
    monkeypatch.setitem(sys.modules, "hermes_plugins.platforms__line.authz_requests", _authz)
    plugin_file = Path(__file__).resolve().parents[2] / "fork-plugins" / "line-whitelist" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_dashboard_line_audit_test", plugin_file)
    api = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = api
    spec.loader.exec_module(api)
    app = FastAPI()
    app.include_router(api.router, prefix="/api/plugins/line-whitelist")
    return TestClient(app), mod.WhitelistStore


API = "/api/plugins/line-whitelist"


def test_dashboard_changes_show_up_in_audit_as_web(env):
    client, make = env
    assert client.post(f"{API}/members/group/Cg/mode", json={"mode": "members"}).status_code == 200
    entries = client.get(f"{API}/audit").json()["entries"]
    assert entries[0]["text"] == "家族群 改為只限指定成員"
    assert (entries[0]["channel"], entries[0]["kind"], entries[0]["result"]) == ("web", "direct", "done")


def test_audit_merges_settled_requests(env):
    client, make = env
    store = make()
    req = store.create_request({"action": "open_chat", "scope": "group", "chat_id": "Cg", "chat_name": "家族群",
                                "origin": "group_command", "requested_by_name": "王小明"})
    pending = client.get(f"{API}/requests").json()["requests"]
    assert pending[0]["before"] == "全員可對話" and pending[0]["after"] == "全員可對話"
    assert pending[0]["channels"][0] == "web"
    assert client.post(f"{API}/requests/{req['id']}/reject").status_code == 200
    [entry] = [e for e in client.get(f"{API}/audit").json()["entries"] if e["kind"] == "request"]
    assert entry["result"] == "rejected" and entry["channel"] == "web"
    assert entry["text"].startswith("家族群：") and "王小明" in entry["origin_label"]


def test_pending_previous_and_undo_ignore(env):
    client, make = env
    store = make()
    store.mark_chat_left("group", "Cg")
    store.record_attempt("Cg", source_type="group", name="家族群")
    store.record_attempt("Cnew", source_type="group", name="新群")
    rows = {p["id"]: p for p in client.get(f"{API}/pending").json()["pending"]}
    assert rows["Cnew"]["previous"] is None
    assert rows["Cg"]["previous"]["mode"] == "all" and rows["Cg"]["previous"]["left_at"]
    client.post(f"{API}/pending/Cnew/ignore")
    assert "Cnew" not in {p["id"] for p in client.get(f"{API}/pending").json()["pending"]}
    assert client.post(f"{API}/ignored/Cnew/restore", json={"to_pending": True}).json()["to_pending"] is True
    assert "Cnew" in {p["id"] for p in client.get(f"{API}/pending").json()["pending"]}


def test_settings_suggest_hermes_allowed_users(env, monkeypatch, tmp_path):
    client, _ = env
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "111, 222,111")
    monkeypatch.delenv("DISCORD_ALLOWED_USERS", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / ".env").write_text("DISCORD_BOT_TOKEN=secret\nDISCORD_ALLOWED_USERS=528,*,1356\n", encoding="utf-8")
    body = client.get(f"{API}/settings").json()
    assert body["suggestions"]["telegram"] == {"source": "TELEGRAM_ALLOWED_USERS", "ids": ["111", "222"]}
    assert body["suggestions"]["discord"] == {"source": "DISCORD_ALLOWED_USERS", "ids": ["528", "1356"]}
    assert "secret" not in json.dumps(body)
    assert body["card_admins"].get("discord", []) == []  # suggestions are never applied on their own


# ---------------------------------------------------------------------------
# one delivery rule for every platform
# ---------------------------------------------------------------------------
class _Home:
    def __init__(self, homes):
        self.homes = homes

    def get_home_channel(self, platform):
        chat = self.homes.get(getattr(platform, "value", str(platform)))
        return types.SimpleNamespace(chat_id=chat) if chat else None


def test_platform_targets_same_rule_everywhere(tmp_path):
    store, _ = _store(tmp_path, {"admins": ["Uboss"], "unauthorized_notify": "telegram:42",
                                 "card_admins": {"discord": ["528"], "telegram": ["42", "7"]}})
    cfg = _Home({"discord": "999", "telegram": "555"})
    assert _authz.platform_targets(store, "telegram", cfg) == ["42", "7"]
    assert _authz.platform_targets(store, "discord", cfg) == ["528"]  # card admins, DM'd by user id
    store.set_card_admins("discord", [])
    # nobody named: no card at all — never the home channel, where it would expose the group's details
    assert _authz.platform_targets(store, "discord", cfg) == []
    assert "discord" not in _authz.card_channels(store)
    assert _authz.platform_targets(store, "line", cfg) == ["Uboss"]


@pytest.mark.asyncio
async def test_broadcast_reaches_every_ticked_platform(tmp_path, monkeypatch):
    store, _ = _store(tmp_path, {"admins": ["Uboss"], "card_admins": {"telegram": ["42"]},
                                 "approval_channels": {"line": False, "telegram": True, "discord": True}})
    calls = []

    class _Ad:
        def __init__(self, name):
            self.name = name

        async def send_whitelist_decision(self, target, **kw):
            calls.append((self.name, target, kw["source_id"]))
            return types.SimpleNamespace(success=True)

    monkeypatch.setattr(_authz, "_runner_adapter", lambda p: _Ad(p))
    cfg = _Home({"discord": "999", "telegram": "555", "line": "Uhome"})
    reached = await _authz.broadcast(store, "send_whitelist_decision", config=cfg,
                                     source_type="group", source_id="Cg", name="x")
    # LINE is unticked; Discord names nobody, so its home channel gets nothing
    assert reached == ["telegram"]
    assert calls == [("telegram", "42", "Cg")]


def test_console_refresh_rereads_env_file(env, monkeypatch, tmp_path):
    client, _ = env
    overlay = importlib.import_module(_pkg.__name__ + ".env_overlay")
    for k in overlay.KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(overlay, "env_path", lambda: tmp_path / ".env")
    monkeypatch.setattr(overlay, "_sig", None)
    monkeypatch.setattr(overlay, "_seen_in_file", set())
    monkeypatch.setitem(sys.modules, "hermes_fork_line_env_overlay", overlay)
    env_file = tmp_path / ".env"
    env_file.write_text("LINE_ALLOWED_USERS=Ua,Ub\n", encoding="utf-8")
    users = lambda: [u["id"] for u in client.get(f"{API}/authorized").json()["users"] if u.get("source") == "env"]
    assert users() == ["Ua", "Ub"]
    env_file.write_text("LINE_ALLOWED_USERS=Ua\n", encoding="utf-8")
    st = env_file.stat()
    os.utime(env_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert users() == ["Ua"]
    os.environ.pop("LINE_ALLOWED_USERS", None)
