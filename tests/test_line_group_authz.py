"""Group authorization end to end: LINE adapter routing → gateway ``_is_user_authorized``.

The adapter and the gateway gate a LINE group message twice. The adapter admits a whitelisted group by
its id; the gateway then re-checks the *sender* against ``LINE_ALLOWED_USERS`` unless something grants
the chat as a whole. These tests run both gates on the same event so a group whitelisted through the
config-backed store (Dashboard / Telegram card / ``line_whitelist`` tool) admits every member, exactly
like an env-listed (``LINE_ALLOWED_GROUPS``) group.
"""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.fork_plugins._plugin_loader import load_fork_plugin

_plugin = load_fork_plugin("platforms/line")
_line = _plugin.adapter
WhitelistStore = _line.WhitelistStore

_AUTH_ENV = ("LINE_ALLOWED_USERS", "LINE_ALLOWED_GROUPS", "LINE_ALLOWED_ROOMS", "LINE_ALLOW_ALL_USERS",
             "GATEWAY_ALLOWED_USERS", "GATEWAY_ALLOW_ALL_USERS")


class _Ctx:
    """Minimal PluginContext: platform registrations land in the real registry, the rest is dropped."""

    def register_platform(self, **kwargs):
        from gateway.platform_registry import PlatformEntry, platform_registry
        fields = {f.name for f in dataclasses.fields(PlatformEntry)}
        platform_registry.register(PlatformEntry(**{k: v for k, v in kwargs.items() if k in fields}))

    def __getattr__(self, name):
        return lambda *a, **k: None


@pytest.fixture
def line_entry(monkeypatch):
    """Register the override's LINE entry (as production does) and restore the previous one after."""
    from gateway.platform_registry import platform_registry
    from hermes_cli.plugins import discover_plugins

    for var in _AUTH_ENV:
        monkeypatch.delenv(var, raising=False)
    discover_plugins()  # the gateway discovers lazily; do it first so it cannot overwrite our entry
    previous = platform_registry.get("line")
    _plugin.register(_Ctx())
    yield
    platform_registry.unregister("line")
    if previous is not None:
        platform_registry.register(previous)


def _store(line_cfg):
    cfg = {"platforms": {"line": line_cfg}}

    def writer(key, value):
        cfg["platforms"]["line"][key] = value

    return WhitelistStore(loader=lambda: cfg, writer=writer)


def _adapter(store):
    from gateway.config import PlatformConfig
    ad = _line.LineAdapter(PlatformConfig(enabled=True, extra={"channel_access_token": "tok",
                                                                "channel_secret": "sec"}))
    ad._bot_user_id = "Ubot"
    ad._client = None
    ad.handle_message = AsyncMock()
    ad._whitelist = store
    return ad


def _runner():
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.run import GatewayRunner
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform("line"): PlatformConfig(enabled=True)})
    runner.pairing_store = SimpleNamespace(is_approved=lambda *_a, **_kw: False)
    return runner


def _group_msg(group_id, user_id, text="@bot hi", mention=True):
    message = {"type": "text", "id": f"m-{user_id}", "text": text}
    if mention:
        message["mention"] = {"mentionees": [{"isSelf": True}]}
    return {"type": "message", "replyToken": "rt", "message": message,
            "source": {"type": "group", "groupId": group_id, "userId": user_id}}


async def _forwarded_source(ad, event):
    await ad._dispatch_event(event)
    if not ad.handle_message.await_count:
        return None
    return ad.handle_message.await_args.args[0].source


@pytest.mark.asyncio
class TestWholeGroupGrant:
    async def test_store_whitelisted_group_admits_unlisted_member(self, line_entry, monkeypatch):
        # A user allowlist exists (the admin's own DM), so the gateway would otherwise re-check senders.
        monkeypatch.setenv("LINE_ALLOWED_USERS", "Uadmin")
        ad = _adapter(_store({"whitelist": {"groups": ["Cstore"]}, "requires_mention": True}))
        source = await _forwarded_source(ad, _group_msg("Cstore", "Ufriend"))
        assert source is not None, "adapter must forward a whitelisted group's @mention"
        assert _runner()._is_user_authorized(source) is True

    async def test_env_whitelisted_group_admits_unlisted_member(self, line_entry, monkeypatch):
        monkeypatch.setenv("LINE_ALLOWED_USERS", "Uadmin")
        monkeypatch.setenv("LINE_ALLOWED_GROUPS", "Cenv")
        ad = _adapter(_store({"requires_mention": True}))
        ad.allowed_groups = {"Cenv"}
        source = await _forwarded_source(ad, _group_msg("Cenv", "Ufriend"))
        assert source is not None
        assert _runner()._is_user_authorized(source) is True

    async def test_unlisted_group_is_not_forwarded(self, line_entry, monkeypatch):
        monkeypatch.setenv("LINE_ALLOWED_USERS", "Uadmin")
        ad = _adapter(_store({"whitelist": {"groups": ["Cother"]}}))
        assert await _forwarded_source(ad, _group_msg("Cstranger", "Ufriend")) is None

    async def test_store_whitelisted_dm_user_is_admitted(self, line_entry, monkeypatch):
        # Same root cause for DMs: a user approved through the store is not in the env allowlist.
        monkeypatch.setenv("LINE_ALLOWED_USERS", "Uadmin")
        ad = _adapter(_store({"whitelist": {"users": ["Ufriend"]}}))
        dm = {"type": "message", "replyToken": "rt", "message": {"type": "text", "id": "d1", "text": "hi"},
              "source": {"type": "user", "userId": "Ufriend"}}
        source = await _forwarded_source(ad, dm)
        assert source is not None
        assert _runner()._is_user_authorized(source) is True

    async def test_members_mode_admits_listed_member_and_admin_only(self, line_entry, monkeypatch):
        monkeypatch.setenv("LINE_ALLOWED_USERS", "Uadmin")
        store = _store({"whitelist": {"groups": ["Cstore"]}, "admins": ["Uboss"]})
        store.add_chat_members("group", "Cstore", ["Ufriend"])
        ad = _adapter(store)
        assert await _forwarded_source(ad, _group_msg("Cstore", "Ufriend")) is not None
        ad.handle_message.reset_mock()
        assert await _forwarded_source(ad, _group_msg("Cstore", "Uboss")) is not None
        ad.handle_message.reset_mock()
        assert await _forwarded_source(ad, _group_msg("Cstore", "Ustranger")) is None

    async def test_members_mode_applies_to_env_listed_groups_too(self, line_entry, monkeypatch):
        monkeypatch.setenv("LINE_ALLOWED_GROUPS", "Cenv")
        store = _store({})
        store.add_chat_members("group", "Cenv", ["Ufriend"])
        ad = _adapter(store)
        ad.allowed_groups = {"Cenv"}
        assert await _forwarded_source(ad, _group_msg("Cenv", "Ustranger")) is None

    async def test_members_mode_refuses_sender_without_user_id(self, line_entry):
        store = _store({"whitelist": {"groups": ["Cstore"]}})
        store.add_chat_members("group", "Cstore", ["Ufriend"])
        ad = _adapter(store)
        event = _group_msg("Cstore", "Ufriend")
        del event["source"]["userId"]  # LINE omits it for non-iOS/Android senders
        assert await _forwarded_source(ad, event) is None

    async def test_non_member_is_still_observed(self, line_entry):
        store = _store({"whitelist": {"groups": ["Cstore"]}})
        store.add_chat_members("group", "Cstore", ["Ufriend"])
        ad = _adapter(store)
        ad._observe_record = AsyncMock()
        assert await _forwarded_source(ad, _group_msg("Cstore", "Ustranger")) is None
        ad._observe_record.assert_awaited_once()

    async def test_reauthorize_uses_the_same_member_verdict(self, line_entry):
        store = _store({"whitelist": {"groups": ["Cstore"]}})
        ad = _adapter(store)
        member = ad.build_source(chat_id="Cstore", chat_type="group", user_id="Ufriend")
        stranger = ad.build_source(chat_id="Cstore", chat_type="group", user_id="Ustranger")
        assert await ad.reauthorize_native_roles(stranger) is True  # "all" mode
        store.add_chat_members("group", "Cstore", ["Ufriend"])
        assert await ad.reauthorize_native_roles(member) is True
        assert await ad.reauthorize_native_roles(stranger) is False
        store.remove_chat_members("group", "Cstore", ["Ufriend"])
        assert await ad.reauthorize_native_roles(member) is False  # emptied list never means "everyone"

    async def test_group_grant_does_not_leak_into_dm(self, line_entry, monkeypatch):
        monkeypatch.setenv("LINE_ALLOWED_USERS", "Uadmin")
        ad = _adapter(_store({"whitelist": {"groups": ["Cstore"]}}))
        dm = {"type": "message", "replyToken": "rt", "message": {"type": "text", "id": "d1", "text": "hi"},
              "source": {"type": "user", "userId": "Ufriend"}}
        assert await _forwarded_source(ad, dm) is None


@pytest.mark.asyncio
class TestKnownMembers:
    async def test_member_joined_records_user_id_without_them_speaking(self, line_entry):
        store = _store({"whitelist": {"groups": ["Cstore"]}})
        ad = _adapter(store)
        ad._resolve_name = AsyncMock(return_value="小明")
        await ad._dispatch_event({"type": "memberJoined", "replyToken": "rt",
                                  "source": {"type": "group", "groupId": "Cstore"},
                                  "joined": {"members": [{"type": "user", "userId": "Unew"}]}})
        assert store.known_members("group", "Cstore")["Unew"]["name"] == "小明"
        assert store.chat_mode("group", "Cstore") == "all"  # recording never changes who may talk
        await ad._dispatch_event({"type": "memberLeft", "source": {"type": "group", "groupId": "Cstore"},
                                  "left": {"members": [{"type": "user", "userId": "Unew"}]}})
        assert "Unew" not in store.known_members("group", "Cstore")

    async def test_unauthorized_group_members_are_not_recorded(self, line_entry):
        store = _store({})
        ad = _adapter(store)
        ad._maybe_notify_new_source = AsyncMock()
        await ad._dispatch_event({"type": "memberJoined", "source": {"type": "group", "groupId": "Cx"},
                                  "joined": {"members": [{"type": "user", "userId": "Unew"}]}})
        assert store.known_members("group", "Cx") == {}

    async def test_speakers_are_recorded_once(self, line_entry):
        store = _store({"whitelist": {"groups": ["Cstore"]}})
        ad = _adapter(store)
        ad._resolve_name = AsyncMock(return_value="Amy")
        ad._observe_record = AsyncMock()
        writes = []
        original = store._write_field
        store._write_field = lambda k, v: (writes.append(k), original(k, v))
        await ad._dispatch_event(_group_msg("Cstore", "Uamy", text="hello", mention=False))
        await ad._dispatch_event(_group_msg("Cstore", "Uamy", text="again", mention=False))
        assert list(store.known_members("group", "Cstore")) == ["Uamy"]
        assert writes.count("known_members") == 1  # the second message does not write again
