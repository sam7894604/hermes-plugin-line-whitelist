"""In-chat admin commands: 授權本群 / 授權 @成員 / 開放全員 / 取消授權."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from tests.fork_plugins._plugin_loader import load_fork_plugin

_line = load_fork_plugin("platforms/line").adapter
parse = _line.parse_admin_command
WhitelistStore = _line.WhitelistStore

BOT = {"isSelf": True, "type": "user"}


def _utf16_len(s):
    return len(s.encode("utf-16-le")) // 2


def _text_with_mentions(*parts):
    """Build (text, mentionees) from parts: plain strings, or dicts {"mention": name, ...extra}."""
    text, mentionees = "", []
    for part in parts:
        if isinstance(part, dict):
            label = "@" + part["mention"]
            m = {k: v for k, v in part.items() if k != "mention"}
            m.update(index=_utf16_len(text), length=_utf16_len(label))
            mentionees.append(m)
            text += label
        else:
            text += part
    return {"type": "text", "id": "m1", "text": text, "mention": {"mentionees": mentionees}}


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------
class TestParse:
    def test_whole_chat_commands(self):
        assert parse(_text_with_mentions({"mention": "bot", **BOT}, " 授權本群")) == ("grant_chat", [])
        assert parse(_text_with_mentions("開放全員 ", {"mention": "bot", **BOT})) == ("open_chat", [])
        assert parse(_text_with_mentions({"mention": "bot", **BOT}, "取消授權")) == ("revoke_chat", [])

    def test_grant_members_collects_mentioned_users(self):
        msg = _text_with_mentions({"mention": "bot", **BOT}, " 授權 ",
                                  {"mention": "小明", "type": "user", "userId": "Ua"}, " ",
                                  {"mention": "小華", "type": "user"})  # userId withheld (no consent)
        assert parse(msg) == ("grant_members", [{"user_id": "Ua", "name": "小明"},
                                                {"user_id": "", "name": "小華"}])

    def test_emoji_before_mentions_uses_utf16_offsets(self):
        # "🐱" is one code point but two UTF-16 units: every later LINE index is shifted by one versus a
        # Python str index, so a naive slice would mangle "@Amy" and leave junk next to the command word.
        msg = _text_with_mentions({"mention": "bot", **BOT}, " 授權 ",
                                  {"mention": "🐱貓", "type": "user", "userId": "Uc"}, " ",
                                  {"mention": "Amy", "type": "user", "userId": "Ua"})
        assert parse(msg) == ("grant_members", [{"user_id": "Uc", "name": "🐱貓"},
                                                {"user_id": "Ua", "name": "Amy"}])
        assert parse(_text_with_mentions("🎉 ", {"mention": "bot", **BOT}, " 授權本群")) is None  # leftover

    def test_requires_bot_mention(self):
        msg = _text_with_mentions({"mention": "someone", "type": "user", "userId": "Ux"}, " 授權本群")
        assert parse(msg) is None
        assert parse({"type": "text", "text": "授權本群"}) is None

    def test_sentences_containing_the_word_are_not_commands(self):
        assert parse(_text_with_mentions({"mention": "bot", **BOT}, " 不要授權本群")) is None
        assert parse(_text_with_mentions({"mention": "bot", **BOT}, " 授權本群 謝謝")) is None
        assert parse(_text_with_mentions({"mention": "bot", **BOT}, " 授權")) is None  # nobody to grant

    def test_everyone_mention_is_not_a_target(self):
        msg = _text_with_mentions({"mention": "bot", **BOT}, " 授權 ", {"mention": "All", "type": "all"})
        assert parse(msg) is None

    def test_missing_spans_fall_back_to_tokens(self):
        msg = {"type": "text", "text": "@bot 授權本群", "mention": {"mentionees": [{"isSelf": True}]}}
        assert parse(msg) == ("grant_chat", [])


# ---------------------------------------------------------------------------
# execution
# ---------------------------------------------------------------------------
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
    ad._send_plain = AsyncMock()
    return ad


def _event(group_id, user_id, msg):
    source = {"type": "group", "groupId": group_id}
    if user_id:
        source["userId"] = user_id
    return {"type": "message", "replyToken": "rt", "source": source, "message": msg}


def _reply(ad):
    ad._send_plain.assert_awaited_once()
    return ad._send_plain.await_args.args[2]


_authz = __import__(_line.__name__.rsplit(".", 1)[0] + ".authz_requests", fromlist=["decide"])


def _confirm_last(store, approve=True):
    """An admin taps ✅ (or ❌) on the web console for the newest queued change."""
    [req] = store.list_requests()
    return _authz.decide(store, req["id"], approve, actor="Uboss", channel="web")


@pytest.mark.asyncio
class TestExecute:
    async def test_admin_grants_unauthorized_group(self):
        store = _store({"admins": ["Uboss"]})
        ad = _adapter(store)
        await ad._dispatch_event(_event("Cnew", "Uboss", _text_with_mentions({"mention": "bot", **BOT}, " 授權本群")))
        assert not store.is_allowed("group", "Cnew")  # typed in the group: only queued
        assert "已送出確認" in _reply(ad)
        ad.handle_message.assert_not_awaited()  # never reaches the agent
        assert _confirm_last(store)[0]
        assert store.is_allowed("group", "Cnew")
        assert store.chat_mode("group", "Cnew") == "all"

    async def test_card_admin_counts_as_admin(self):
        store = _store({"card_admins": {"line": ["Uhelper"]}})
        ad = _adapter(store)
        await ad._dispatch_event(_event("Cnew", "Uhelper", _text_with_mentions({"mention": "bot", **BOT}, " 授權本群")))
        assert store.list_requests()[0]["requested_by"] == "line:Uhelper"

    async def test_non_admin_is_refused(self):
        store = _store({"admins": ["Uboss"]})
        ad = _adapter(store)
        await ad._dispatch_event(_event("Cnew", "Umallory", _text_with_mentions({"mention": "bot", **BOT}, " 授權本群")))
        assert not store.is_allowed("group", "Cnew")
        assert "只有管理員" in _reply(ad)
        ad.handle_message.assert_not_awaited()

    async def test_sender_without_user_id_is_not_admin(self):
        store = _store({"admins": ["Uboss"]})
        ad = _adapter(store)
        await ad._dispatch_event(_event("Cnew", None, _text_with_mentions({"mention": "bot", **BOT}, " 授權本群")))
        assert not store.is_allowed("group", "Cnew")

    async def test_grant_members_then_open_then_revoke(self):
        store = _store({"admins": ["Uboss"]})
        ad = _adapter(store)
        msg = _text_with_mentions({"mention": "bot", **BOT}, " 授權 ",
                                  {"mention": "小明", "type": "user", "userId": "Ua"}, " ",
                                  {"mention": "小華", "type": "user"})
        await ad._dispatch_event(_event("Cg", "Uboss", msg))
        reply = _reply(ad)
        assert "只限指定成員" in reply and "@小華" in reply  # withheld id is named, not silently dropped
        assert _confirm_last(store)[0]
        assert store.is_allowed("group", "Cg")
        assert store.chat_mode("group", "Cg") == "members"
        assert store.chat_members("group", "Cg") == ["Ua"]
        assert store._chat_meta("group", "Cg")["member_names"] == {"Ua": "小明"}

        ad._send_plain.reset_mock()
        await ad._dispatch_event(_event("Cg", "Uboss", _text_with_mentions({"mention": "bot", **BOT}, " 開放全員")))
        assert "已送出確認" in _reply(ad)
        assert store.chat_mode("group", "Cg") == "members"
        _confirm_last(store)
        assert store.chat_mode("group", "Cg") == "all"

        ad._send_plain.reset_mock()
        await ad._dispatch_event(_event("Cg", "Uboss", _text_with_mentions({"mention": "bot", **BOT}, " 取消授權")))
        assert "已送出確認" in _reply(ad)
        assert store.is_allowed("group", "Cg")
        _confirm_last(store)
        assert not store.is_allowed("group", "Cg")

    async def test_grant_members_without_any_user_id_changes_nothing(self):
        store = _store({"admins": ["Uboss"], "whitelist": {"groups": ["Cg"]}})
        ad = _adapter(store)
        msg = _text_with_mentions({"mention": "bot", **BOT}, " 授權 ", {"mention": "小華", "type": "user"})
        await ad._dispatch_event(_event("Cg", "Uboss", msg))
        assert store.chat_mode("group", "Cg") == "all"
        assert "模式未變更" in _reply(ad)

    async def test_open_chat_requires_authorized_group(self):
        store = _store({"admins": ["Uboss"]})
        ad = _adapter(store)
        await ad._dispatch_event(_event("Cg", "Uboss", _text_with_mentions({"mention": "bot", **BOT}, " 開放全員")))
        assert not store.is_allowed("group", "Cg")
        assert "尚未授權" in _reply(ad)

    async def test_env_listed_group_cannot_be_revoked_from_chat(self):
        store = _store({"admins": ["Uboss"]})
        ad = _adapter(store)
        ad.allowed_groups = {"Cenv"}
        await ad._dispatch_event(_event("Cenv", "Uboss", _text_with_mentions({"mention": "bot", **BOT}, " 取消授權")))
        assert "LINE_ALLOWED_GROUPS" in _reply(ad)

    async def test_ordinary_message_still_reaches_agent(self):
        store = _store({"admins": ["Uboss"], "whitelist": {"groups": ["Cg"]}})
        ad = _adapter(store)
        await ad._dispatch_event(_event("Cg", "Ufriend", _text_with_mentions({"mention": "bot", **BOT}, " 不要授權本群")))
        ad._send_plain.assert_not_awaited()
        ad.handle_message.assert_awaited_once()
