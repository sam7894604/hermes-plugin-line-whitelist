"""Dashboard members-only endpoints, run against the REAL WhitelistStore (in-memory config)."""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.fork_plugins._plugin_loader import load_fork_plugin

# Bound once at import: other tests swap ``sys.modules[...whitelist_store]`` for fakes.
_real_store_module = sys.modules[load_fork_plugin("platforms/line").adapter.WhitelistStore.__module__]
RealStore = _real_store_module.WhitelistStore
RealError = _real_store_module.WhitelistError


@pytest.fixture
def cfg(monkeypatch):
    data = {"platforms": {"line": {"whitelist": {"groups": ["Cg"]}, "admins": ["Uboss"]}}}

    def writer(key, value):
        data["platforms"]["line"][key] = value

    mod = types.ModuleType("hermes_plugins.platforms__line.whitelist_store")
    mod.WhitelistStore = lambda *a, **k: RealStore(loader=lambda: data, writer=writer)
    mod.WhitelistError = RealError
    # The dashboard resolves the store from the first loaded ``...platforms__line...whitelist_store``.
    for name in [n for n in sys.modules if n.startswith("hermes_plugins.platforms__line") and n.endswith(".whitelist_store")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "hermes_plugins.platforms__line.whitelist_store", mod)
    return data


@pytest.fixture
def client(cfg):
    plugin_file = Path(__file__).resolve().parents[2] / "fork-plugins" / "line-whitelist" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_dashboard_line_members_test", plugin_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    app = FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/line-whitelist")
    return TestClient(app)


API = "/api/plugins/line-whitelist"


def test_group_rows_carry_mode(client):
    groups = client.get(f"{API}/authorized").json()["groups"]
    assert groups[0]["id"] == "Cg" and groups[0]["mode"] == "all" and groups[0]["member_count"] == 0


def test_add_members_switches_mode_and_lists_known(client, cfg):
    cfg["platforms"]["line"]["meta"] = {"groups": {"Cg": {"known_members": {
        "Ua": {"name": "Amy", "seen_at": 2}, "Ub": {"name": "Bob", "seen_at": 1}}}}}
    res = client.post(f"{API}/members/group/Cg", json={"user_ids": ["Ua"]})
    assert res.status_code == 200
    body = res.json()
    assert body["mode"] == "members"
    assert body["members"] == [{"id": "Ua", "name": "Amy"}]
    assert [(k["id"], k["is_member"]) for k in body["known"]] == [("Ua", True), ("Ub", False)]
    assert client.get(f"{API}/authorized").json()["groups"][0]["member_count"] == 1


def test_remove_member_keeps_members_mode(client):
    client.post(f"{API}/members/group/Cg", json={"user_ids": ["Ua"]})
    body = client.delete(f"{API}/members/group/Cg/Ua").json()
    assert body["mode"] == "members" and body["members"] == []


def test_mode_toggle(client):
    assert client.post(f"{API}/members/group/Cg/mode", json={"mode": "members"}).json()["mode"] == "members"
    assert client.post(f"{API}/members/group/Cg/mode", json={"mode": "all"}).json()["mode"] == "all"
    assert client.post(f"{API}/members/group/Cg/mode", json={"mode": "x"}).status_code == 400


def test_validation(client):
    assert client.post(f"{API}/members/user/Ua", json={"user_ids": ["Ub"]}).status_code == 400
    assert client.post(f"{API}/members/group/Cg", json={"user_ids": []}).status_code == 400
    assert client.post(f"{API}/members/group/Cg", json={"user_ids": ["Cnotauser"]}).status_code == 400


def test_ignored_list_and_restore(client, cfg):
    cfg["platforms"]["line"]["unauthorized_seen"] = {"Cspam": {
        "source_type": "group", "name": "廣告群", "status": "ignored", "ignored_at": 5, "count": 2}}
    rows = client.get(f"{API}/ignored").json()["ignored"]
    assert [(r["id"], r["name"]) for r in rows] == [("Cspam", "廣告群")]
    assert client.post(f"{API}/ignored/Cspam/restore").json() == {"ok": True, "restored": True, "id": "Cspam"}
    assert client.get(f"{API}/ignored").json()["ignored"] == []
    assert client.post(f"{API}/ignored/Cspam/restore").json()["restored"] is False  # idempotent


def test_requests_listed_and_decided_from_the_web_console(client, cfg):
    store = RealStore(loader=lambda: cfg, writer=lambda k, v: cfg["platforms"]["line"].__setitem__(k, v))
    req = store.create_request({"action": "grant_members", "scope": "group", "chat_id": "Cg",
                                "user_ids": ["Ua"], "names": {"Ua": "小明"}, "origin": "group_command"})
    rows = client.get(f"{API}/requests").json()["requests"]
    assert [r["id"] for r in rows] == [req["id"]]
    assert "小明" in rows[0]["text"] and "只限指定成員" in rows[0]["text"]
    res = client.post(f"{API}/requests/{req['id']}/approve")
    assert res.status_code == 200 and "已改為只限指定成員" in res.json()["message"]
    assert client.get(f"{API}/members/group/Cg").json()["members"] == [{"id": "Ua", "name": "小明"}]
    assert client.post(f"{API}/requests/{req['id']}/reject").status_code == 409  # already settled
    assert client.get(f"{API}/requests").json()["requests"] == []


def test_approval_channels_setting(client, cfg):
    assert client.post(f"{API}/settings/approval_channels", json={"value": {"telegram": False}}).status_code == 200
    settings = client.get(f"{API}/settings").json()["settings"]
    assert settings["approval_channels"] == {"web": True, "line": True, "telegram": False, "discord": True}
    # A partial value keeps the other switches (a dropped "off" would read as the default, on).
    client.post(f"{API}/settings/approval_channels", json={"value": {"line": True}})
    assert client.get(f"{API}/settings").json()["settings"]["approval_channels"]["telegram"] is False
    assert client.post(f"{API}/settings/approval_channels", json={"value": "no"}).status_code == 400


def test_line_admins_editable_but_never_empty(client, cfg):
    assert client.get(f"{API}/admins").json()["admins"] == ["Uboss"]
    assert client.get(f"{API}/settings").json()["admins"] == ["Uboss"]
    assert client.post(f"{API}/admins/Unew").json()["admins"] == ["Uboss", "Unew"]
    assert client.post(f"{API}/admins/Unew").json()["admins"] == ["Uboss", "Unew"]  # idempotent
    assert client.post(f"{API}/admins/Cgroup").status_code == 400
    assert client.delete(f"{API}/admins/Unknown").json()["admins"] == ["Uboss", "Unew"]
    assert client.delete(f"{API}/admins/Uboss").json()["admins"] == ["Unew"]
    assert client.delete(f"{API}/admins/Unew").status_code == 400  # never the last one
    assert cfg["platforms"]["line"]["admins"] == ["Unew"]
    # No whole-list replace: a page holding an empty list has nothing to overwrite with.
    assert client.post(f"{API}/admins", json={"ids": ["Uonly"]}).status_code == 405


def test_card_admins_change_one_at_a_time(client, cfg):
    cfg["platforms"]["line"]["card_admins"] = {"telegram": ["1", "2"], "discord": ["9"]}
    assert client.post(f"{API}/card-admins/telegram/3").json()["ids"] == ["1", "2", "3"]
    assert client.delete(f"{API}/card-admins/telegram/1").json()["ids"] == ["2", "3"]
    assert cfg["platforms"]["line"]["card_admins"] == {"telegram": ["2", "3"], "discord": ["9"]}


def test_unreadable_config_is_an_error_not_an_empty_list(client, monkeypatch):
    def broken():
        raise OSError("boom")

    store = RealStore(loader=broken, writer=lambda k, v: pytest.fail("wrote over an unreadable config"))
    monkeypatch.setattr(sys.modules["hermes_plugins.platforms__line.whitelist_store"], "WhitelistStore", lambda: store)
    for path in ("settings", "authorized", "admins", "pending"):
        res = client.get(f"{API}/{path}")
        assert res.status_code == 503 and "config.yaml" in res.json()["detail"], path
    assert client.post(f"{API}/admins/Unew").status_code == 503


def test_entry_name_note_and_mention_override(client, cfg):
    res = client.post(f"{API}/entry/group/Cg", json={"name": "家人", "note": "週末", "requires_mention": False})
    assert res.status_code == 200
    row = client.get(f"{API}/authorized").json()["groups"][0]
    assert (row["name"], row["note"], row["requires_mention"]) == ("家人", "週末", False)
    client.post(f"{API}/entry/group/Cg", json={"requires_mention": "inherit"})
    assert client.get(f"{API}/authorized").json()["groups"][0]["requires_mention"] is None
    assert client.post(f"{API}/entry/group/Cg", json={"requires_mention": "maybe"}).status_code == 400
    assert client.post(f"{API}/entry/user/Ux", json={"requires_mention": True}).status_code == 400


def test_left_chats_listed_and_reapproved_with_their_mode(client, cfg):
    store = RealStore(loader=lambda: cfg, writer=lambda k, v: cfg["platforms"]["line"].__setitem__(k, v))
    store.add_chat_members("group", "Cg", ["Ua"])
    store.mark_chat_left("group", "Cg")
    left = client.get(f"{API}/left").json()["left"]
    assert [(c["id"], c["mode"], c["member_count"]) for c in left] == [("Cg", "members", 1)]
    assert client.post(f"{API}/whitelist", json={"scope": "group", "id": "Cg"}).status_code == 200
    assert client.get(f"{API}/left").json()["left"] == []
    assert client.get(f"{API}/authorized").json()["groups"][0]["mode"] == "members"


def test_pending_rows_say_where_the_chat_stands(client, cfg):
    store = RealStore(loader=lambda: cfg, writer=lambda k, v: cfg["platforms"]["line"].__setitem__(k, v))
    store.record_attempt("Cnew", source_type="group", name="新群")
    rows = client.get(f"{API}/pending").json()["pending"]
    assert rows[0]["id"] == "Cnew" and "從未授權過" in rows[0]["state"]
