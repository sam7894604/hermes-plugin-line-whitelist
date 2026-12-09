"""LINE permission flow: bot-left revocation, in-chat 取消授權 @成員 / 名單, ignore-undo, DM applicant context,
and runtime state kept in its own JSON file instead of config.yaml."""
from __future__ import annotations

import importlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from tests.fork_plugins._plugin_loader import load_fork_plugin

_pkg = load_fork_plugin("platforms/line")
_line = _pkg.adapter
_store_mod = importlib.import_module(_line.WhitelistStore.__module__)
_notify = importlib.import_module(_pkg.__name__ + ".whitelist_notify")
_authz = importlib.import_module(_pkg.__name__ + ".authz_requests")
WhitelistStore = _line.WhitelistStore
FileState = _store_mod.FileState
parse = _line.parse_admin_command

BOT = {"isSelf": True, "type": "user"}


def _utf16_len(s):
    return len(s.encode("utf-16-le")) // 2


def _msg(*parts):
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


class _Cfg:
    def __init__(self, line=None):
        self.data = {"platforms": {"line": line or {}}}
        self.writes = []

    def loader(self):
        return json.loads(json.dumps(self.data))

    def writer(self, key, value):
        self.writes.append(key)
        self.data["platforms"]["line"][key] = value

    @property
    def line(self):
        return self.data["platforms"]["line"]


def _store(line=None):
    cfg = _Cfg(line)
    return WhitelistStore(loader=cfg.loader, writer=cfg.writer), cfg


def _file_store(tmp_path, line=None):
    cfg = _Cfg(line)
    state = FileState(tmp_path / "line_whitelist_state.json")
    return WhitelistStore(loader=cfg.loader, writer=cfg.writer, state=state), cfg, state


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
    return {"type": "message", "replyToken": "rt", "message": msg,
            "source": {"type": "group", "groupId": group_id, "userId": user_id}}


def _reply(ad):
    ad._send_plain.assert_awaited_once()
    return ad._send_plain.await_args.args[2]


def _confirm(store, approve=True, channel="web"):
    [req] = store.list_requests()
    return _authz.decide(store, req["id"], approve, actor="Uboss", channel=channel)


def _bump_many(path, tag, n):
    state = FileState(path)
    for i in range(n):
        state.update("seen", lambda d, k=f"{tag}{i}": d.__setitem__(k, 1))


# ---------------------------------------------------------------------------
# runtime state lives in its own file
# ---------------------------------------------------------------------------
class TestStateFile:
    def test_unauthorized_attempts_never_touch_config(self, tmp_path):
        store, cfg, state = _file_store(tmp_path)
        for _ in range(3):
            store.record_attempt("Ustranger", platform="line", source_type="dm", name="陌生人")
        assert cfg.writes == []
        assert state.load()["unauthorized_seen"]["Ustranger"]["count"] == 3
        assert [p["id"] for p in store.list_pending()] == ["Ustranger"]

    def test_legacy_config_rows_are_read_then_migrated_on_first_write(self, tmp_path):
        store, cfg, state = _file_store(tmp_path, {"unauthorized_seen": {"Cold": {
            "first_seen": 1.0, "count": 2, "source_type": "group", "status": "pending"}}})
        assert [p["id"] for p in store.list_pending()] == ["Cold"]  # read straight from config.yaml
        store.record_attempt("Unew", platform="line", source_type="dm")
        assert set(state.load()["unauthorized_seen"]) == {"Cold", "Unew"}
        assert cfg.line["unauthorized_seen"] is None  # legacy copy retired

    def test_known_members_move_out_of_meta(self, tmp_path):
        store, cfg, state = _file_store(tmp_path, {
            "whitelist": {"groups": ["Cg"]},
            "meta": {"groups": {"Cg": {"name": "家", "known_members": {"Ua": {"name": "Amy", "seen_at": 1}}}}}})
        assert store.known_members("group", "Cg") == {"Ua": {"name": "Amy", "seen_at": 1}}
        assert store.record_known_member("group", "Cg", "Ub", name="Bob") is True
        assert set(state.load()["known_members"]["group:Cg"]) == {"Ua", "Ub"}
        assert "known_members" not in cfg.line["meta"]["groups"]["Cg"]
        assert cfg.line["meta"]["groups"]["Cg"]["name"] == "家"  # the rest of meta is untouched
        cfg.writes.clear()
        store.record_known_member("group", "Cg", "Uc", name="Cat")
        assert cfg.writes == []  # once migrated, a new speaker never rewrites config.yaml

    def test_corrupt_file_is_moved_aside_not_overwritten(self, tmp_path):
        state = FileState(tmp_path / "s.json")
        assert state.load() == {}
        (tmp_path / "s.json").write_text('{"unauthorized_seen": {"Ux": ')  # torn / hand-edited
        assert state.load() == {}
        state.update("k", lambda d: d.update(a=1))
        assert state.load() == {"k": {"a": 1}}
        [backup] = list(tmp_path.glob("s.json.corrupt-*"))
        assert backup.read_text() == '{"unauthorized_seen": {"Ux": '  # recoverable by hand

    def test_concurrent_processes_do_not_lose_writes(self, tmp_path):
        import multiprocessing

        path = tmp_path / "s.json"
        ctx = multiprocessing.get_context("fork")
        procs = [ctx.Process(target=_bump_many, args=(str(path), tag, 60)) for tag in ("a", "b", "c")]
        for p in procs:
            p.start()
        for p in procs:
            p.join(60)
        assert len(FileState(path).load()["seen"]) == 180


# ---------------------------------------------------------------------------
# the bot leaves a group
# ---------------------------------------------------------------------------
class TestBotLeft:
    def test_revokes_but_keeps_the_members_only_setting(self):
        store, _ = _store({"whitelist": {"groups": ["Cg"]}})
        store.add_chat_members("group", "Cg", ["Ua"])
        store.record_known_member("group", "Cg", "Ub", name="Bob")
        assert store.mark_chat_left("group", "Cg") is True
        assert not store.is_allowed("group", "Cg")
        meta = store._chat_meta("group", "Cg")
        assert meta["left_at"] and meta["mode"] == "members" and meta["members"] == ["Ua"]
        assert store.known_members("group", "Cg") == {}
        # Kicked + re-invited + approved: back to "listed members only", not quietly open to everyone.
        store.record_attempt("Cg", source_type="group")
        assert store.approve_pending("Cg", added_by="t")["approved"]
        assert store.chat_mode("group", "Cg") == "members" and store.chat_members("group", "Cg") == ["Ua"]
        assert "left_at" not in store._chat_meta("group", "Cg")

    def test_ignore_survives_a_kick_and_reinvite(self):
        store, _ = _store({"whitelist": {"groups": ["Cg"]}})
        store.ignore_pending("Cg")
        store.mark_chat_left("group", "Cg")
        assert store.should_notify_unauthorized("Cg") is False

    def test_stale_leave_after_reapproval_is_ignored(self):
        store, _ = _store({})
        store.add("group", "Cg", added_by="t")
        old_event = store._chat_meta("group", "Cg")["added_at"] - 60
        assert store.mark_chat_left("group", "Cg", event_time=old_event) is False
        assert store.is_allowed("group", "Cg")

    def test_unknown_chat_leaves_no_trace(self):
        store, cfg = _store({})
        assert store.mark_chat_left("group", "Cnever") is False
        assert "meta" not in cfg.line

    @pytest.mark.asyncio
    async def test_leave_event_revokes_and_tells_admins(self):
        store, _ = _store({"whitelist": {"groups": ["Cg"]}, "meta": {"groups": {"Cg": {"name": "家族旅遊"}}}})
        ad = _adapter(store)
        with patch.object(_notify, "notify_admins_text", AsyncMock(return_value=True)) as note:
            await ad._dispatch_event({"type": "leave", "source": {"type": "group", "groupId": "Cg"}})
        assert not store.is_allowed("group", "Cg")
        text = note.await_args.args[2]
        assert "家族旅遊" in text and "自動取消授權" in text

    @pytest.mark.asyncio
    async def test_leave_of_unlisted_group_is_silent(self):
        store, _ = _store({})
        ad = _adapter(store)
        with patch.object(_notify, "notify_admins_text", AsyncMock()) as note:
            await ad._dispatch_event({"type": "leave", "source": {"type": "group", "groupId": "Cx"}})
        note.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_env_listed_group_is_reported_not_touched(self):
        store, cfg = _store({"whitelist": {"groups": ["Cenv"]}})
        store.add_chat_members("group", "Cenv", ["Ua"])
        ad = _adapter(store)
        ad.allowed_groups = {"Cenv"}
        with patch.object(_notify, "notify_admins_text", AsyncMock()) as note:
            await ad._dispatch_event({"type": "leave", "source": {"type": "group", "groupId": "Cenv"}})
        assert "LINE_ALLOWED" in note.await_args.args[2]
        assert store.is_allowed("group", "Cenv") and "left_at" not in store._chat_meta("group", "Cenv")

    @pytest.mark.asyncio
    async def test_notice_says_the_restriction_is_kept(self):
        store, _ = _store({"whitelist": {"groups": ["Cg"]}})
        store.add_chat_members("group", "Cg", ["Ua"])
        ad = _adapter(store)
        with patch.object(_notify, "notify_admins_text", AsyncMock()) as note:
            await ad._dispatch_event({"type": "leave", "source": {"type": "group", "groupId": "Cg"}})
        assert "只限指定成員 1 位" in note.await_args.args[2]

    @pytest.mark.asyncio
    async def test_member_who_leaves_loses_their_place(self):
        store, _ = _store({"whitelist": {"groups": ["Cg"]}})
        store.add_chat_members("group", "Cg", ["Ua", "Ub"])
        ad = _adapter(store)
        await ad._dispatch_event({"type": "memberLeft", "source": {"type": "group", "groupId": "Cg"},
                                  "left": {"members": [{"type": "user", "userId": "Ua"}]}})
        assert store.chat_members("group", "Cg") == ["Ub"]


# ---------------------------------------------------------------------------
# in-chat commands
# ---------------------------------------------------------------------------
class TestParse:
    def test_revoke_with_mentions_targets_members(self):
        msg = _msg({"mention": "bot", **BOT}, " 取消授權 ", {"mention": "小明", "type": "user", "userId": "Ua"})
        assert parse(msg) == ("revoke_members", [{"user_id": "Ua", "name": "小明"}])

    def test_revoke_with_withheld_ids_never_falls_back_to_whole_chat(self):
        msg = _msg({"mention": "bot", **BOT}, " 取消授權 ", {"mention": "小華", "type": "user"})
        assert parse(msg) == ("revoke_members", [{"user_id": "", "name": "小華"}])

    def test_revoke_with_everyone_mention_is_not_a_chat_revoke(self):
        msg = _msg({"mention": "bot", **BOT}, " 取消授權 ", {"mention": "All", "type": "all"})
        assert parse(msg) == ("revoke_members", [])

    def test_status_words(self):
        assert parse(_msg({"mention": "bot", **BOT}, " 名單")) == ("status", [])
        assert parse(_msg({"mention": "bot", **BOT}, " 權限")) == ("status", [])


@pytest.mark.asyncio
class TestCommands:
    async def test_revoke_member_warns_when_list_empties(self):
        store, _ = _store({"admins": ["Uboss"], "whitelist": {"groups": ["Cg"]}})
        store.add_chat_members("group", "Cg", ["Ua"], names={"Ua": "小明"})
        ad = _adapter(store)
        msg = _msg({"mention": "bot", **BOT}, " 取消授權 ", {"mention": "小明", "type": "user", "userId": "Ua"})
        await ad._dispatch_event(_event("Cg", "Uboss", msg))
        reply = _reply(ad)
        assert "@小明" in reply and "只剩管理員" in reply  # the warning comes BEFORE the admin confirms
        assert store.chat_members("group", "Cg") == ["Ua"]
        done, text = _confirm(store)
        assert done and "只有管理員" in text
        assert store.is_allowed("group", "Cg")  # the chat itself stays authorized
        assert store.chat_members("group", "Cg") == []

    async def test_revoke_member_keeps_others(self):
        store, _ = _store({"admins": ["Uboss"], "whitelist": {"groups": ["Cg"]}})
        store.add_chat_members("group", "Cg", ["Ua", "Ub"])
        ad = _adapter(store)
        msg = _msg({"mention": "bot", **BOT}, " 取消授權 ", {"mention": "小明", "type": "user", "userId": "Ua"})
        await ad._dispatch_event(_event("Cg", "Uboss", msg))
        assert "剩 1 位" in _reply(ad)
        assert "剩 1 位" in _confirm(store)[1]
        assert store.chat_members("group", "Cg") == ["Ub"]

    async def test_revoke_member_by_non_admin_is_refused(self):
        store, _ = _store({"admins": ["Uboss"], "whitelist": {"groups": ["Cg"]}})
        store.add_chat_members("group", "Cg", ["Ua"])
        ad = _adapter(store)
        msg = _msg({"mention": "bot", **BOT}, " 取消授權 ", {"mention": "小明", "type": "user", "userId": "Ua"})
        await ad._dispatch_event(_event("Cg", "Ua", msg))
        assert store.chat_members("group", "Cg") == ["Ua"]
        assert "只有管理員" in _reply(ad)

    async def test_status_lists_members_and_flags_empty(self):
        store, _ = _store({"admins": ["Uboss"], "whitelist": {"groups": ["Cg"]}})
        store.add_chat_members("group", "Cg", ["Ua"], names={"Ua": "小明"})
        ad = _adapter(store)
        await ad._dispatch_event(_event("Cg", "Uboss", _msg({"mention": "bot", **BOT}, " 名單")))
        reply = _reply(ad)
        assert "只限指定成員（1 位）" in reply and "小明" in reply
        store.remove_chat_members("group", "Cg", ["Ua"])
        ad._send_plain.reset_mock()
        await ad._dispatch_event(_event("Cg", "Uboss", _msg({"mention": "bot", **BOT}, " 名單")))
        assert "名單是空的" in _reply(ad)

    async def test_status_from_a_member_goes_to_the_assistant(self):
        store, _ = _store({"admins": ["Uboss"], "whitelist": {"groups": ["Cg"]}, "requires_mention": True})
        ad = _adapter(store)
        await ad._dispatch_event(_event("Cg", "Ufriend", _msg({"mention": "bot", **BOT}, " 權限")))
        ad._send_plain.assert_not_awaited()
        ad.handle_message.assert_awaited_once()

    async def test_redelivered_old_command_is_dropped(self):
        import time as _t
        store, _ = _store({"admins": ["Uboss"]})
        ad = _adapter(store)
        event = _event("Cx", "Uboss", _msg({"mention": "bot", **BOT}, " 授權本群"))
        event["timestamp"] = int((_t.time() - 3600) * 1000)
        await ad._dispatch_event(event)
        ad._send_plain.assert_not_awaited()
        assert store.list_requests() == []

    async def test_status_in_unauthorized_group(self):
        store, _ = _store({"admins": ["Uboss"]})
        ad = _adapter(store)
        await ad._dispatch_event(_event("Cx", "Uboss", _msg({"mention": "bot", **BOT}, " 權限")))
        assert "尚未授權" in _reply(ad)
        assert not store.is_allowed("group", "Cx")


# ---------------------------------------------------------------------------
# unauthorized sources: Chinese reply, DM applicant context, ignore undo
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
class TestUnauthorized:
    async def test_dm_reply_is_chinese_and_card_names_the_group(self):
        store, _ = _store({"whitelist": {"groups": ["Cg"]}, "meta": {"groups": {"Cg": {"name": "週末讀書會"}}}})
        store.record_known_member("group", "Cg", "Ua", name="Amy")
        ad = _adapter(store)
        ad._resolve_name = AsyncMock(return_value="Amy")
        ad._notify_admin_unauthorized = AsyncMock()
        await ad._dispatch_event({"type": "message", "replyToken": "rt",
                                  "message": {"type": "text", "id": "m", "text": "hi"},
                                  "source": {"type": "user", "userId": "Ua"}})
        assert "權限" in _reply(ad)
        display = ad._notify_admin_unauthorized.await_args.kwargs["display"]
        assert display == "Amy · 已在群組：週末讀書會"
        assert store.list_pending()[0]["name"] == "Amy"  # the queue keeps the bare name

    async def test_group_membership_never_grants_dm(self):
        store, _ = _store({"whitelist": {"groups": ["Cg"]}})
        store.add_chat_members("group", "Cg", ["Ua"])
        assert store.is_allowed("dm", "Ua") is False
        assert store.chats_with_member("Ua") == [{"scope": "group", "id": "Cg", "name": "", "listed": True}]


class TestIgnore:
    def test_list_and_undo(self):
        store, _ = _store({})
        store.record_attempt("Cspam", platform="line", source_type="group", name="廣告群")
        store.mark_unauthorized_notified("Cspam")
        store.ignore_pending("Cspam")
        assert store.list_pending() == []
        rows = store.list_ignored()
        assert [(r["id"], r["name"], r["source_type"]) for r in rows] == [("Cspam", "廣告群", "group")]
        assert rows[0]["ignored_at"]
        assert store.should_notify_unauthorized("Cspam") is False
        assert store.unignore("Cspam") is True
        assert store.list_ignored() == []
        assert store.should_notify_unauthorized("Cspam") is True  # the next message asks again
        assert store.unignore("Cspam") is False


def test_notify_text_is_chinese():
    import asyncio
    store, _ = _store({"unauthorized_notify": "telegram:1"})
    sent = AsyncMock()
    with patch.object(_notify, "_platform_sender", return_value=sent), \
            patch("gateway.run._gateway_runner_ref", return_value=None, create=True):
        ok = asyncio.run(_notify.notify_unauthorized(
            store, None, source_type="dm", source_id="Ux", display="小明"))
    assert ok is True
    text = sent.await_args.args[3]
    assert "未授權的私訊" in text and "小明" in text and "Ux" in text


# ---------------------------------------------------------------------------
# confirmation channels
# ---------------------------------------------------------------------------
def _postback(user_id, rid, ok=1, chat="user"):
    source = {"type": chat, "userId": user_id}
    if chat == "group":
        source["groupId"] = "Cg"
    return {"type": "postback", "replyToken": "rt", "source": source,
            "postback": {"data": json.dumps({"action": "authz", "id": rid, "ok": ok})}}


@pytest.mark.asyncio
class TestLineDmConfirmation:
    def _queued(self):
        store, _ = _store({"admins": ["Uboss"]})
        req = store.create_request({"action": "grant_chat", "scope": "group", "chat_id": "Cg",
                                    "origin": "group_command"})
        return store, req

    async def test_admin_taps_confirm_in_their_dm(self):
        store, req = self._queued()
        ad = _adapter(store)
        await ad._dispatch_event(_postback("Uboss", req["id"]))
        assert store.is_allowed("group", "Cg")
        assert "已授權本群" in _reply(ad)
        assert store.get_request(req["id"])["decided_via"] == "line"

    async def test_non_admin_tap_is_refused(self):
        store, req = self._queued()
        ad = _adapter(store)
        await ad._dispatch_event(_postback("Umallory", req["id"]))
        assert not store.is_allowed("group", "Cg")
        assert "只有管理員" in _reply(ad)

    async def test_tap_inside_a_group_does_not_count(self):
        store, req = self._queued()
        ad = _adapter(store)
        await ad._dispatch_event(_postback("Uboss", req["id"], chat="group"))
        assert not store.is_allowed("group", "Cg")
        assert store.get_request(req["id"])["status"] == "pending"

    async def test_reject_and_disabled_channel(self):
        store, req = self._queued()
        ad = _adapter(store)
        store.set_setting("approval_channels", {"line": False})
        await ad._dispatch_event(_postback("Uboss", req["id"]))
        assert "沒有開放" in _reply(ad) and not store.is_allowed("group", "Cg")
        store.set_setting("approval_channels", {"line": True})
        ad._send_plain.reset_mock()
        await ad._dispatch_event(_postback("Uboss", req["id"], ok=0))
        assert "已拒絕" in _reply(ad) and not store.is_allowed("group", "Cg")

    async def test_card_is_pushed_to_each_line_admin(self):
        store, req = self._queued()
        store.set_card_admins("line", ["Uhelper"])
        ad = _adapter(store)
        ad._client = SimpleNamespace(push=AsyncMock())
        reached = await _authz.deliver(store, req, line_adapter=ad)
        assert reached == ["web", "line"]
        targets = [c.args[0] for c in ad._client.push.await_args_list]
        assert targets == ["Uhelper", "Uboss"]
        text, card = ad._client.push.await_args.args[1]
        assert "從未授權過的新群組" in text["text"]
        data = [json.loads(a["data"]) for a in card["template"]["actions"]]
        assert data == [{"action": "authz", "id": req["id"], "ok": 1}, {"action": "authz", "id": req["id"], "ok": 0}]


class TestRequests:
    def test_expired_request_cannot_be_confirmed(self):
        store, _ = _store({})
        req = store.create_request({"action": "add", "scope": "dm", "chat_id": "Ux", "origin": "agent_tool"})
        store._state_update("authz_requests", lambda t: t[req["id"]].update(expires_at=1))
        done, text = _authz.decide(store, req["id"], True, actor="a", channel="web")
        assert not done and "過期" in text and not store.is_allowed("dm", "Ux")

    def test_same_pending_change_is_not_duplicated(self):
        store, _ = _store({})
        a = store.create_request({"action": "add", "scope": "dm", "chat_id": "Ux"})
        b = store.create_request({"action": "add", "scope": "dm", "chat_id": "Ux"})
        assert a["id"] == b["id"] and len(store.list_requests()) == 1

    def test_card_tells_a_reinvited_group_from_a_new_one(self):
        store, _ = _store({"whitelist": {"groups": ["Cold"]}, "meta": {"groups": {"Cold": {"name": "家族旅遊"}}}})
        store.add_chat_members("group", "Cold", ["Ua"])
        store.mark_chat_left("group", "Cold")
        old = _authz.chat_state_line(store, "group", "Cold")
        assert "先前授權過" in old and "只限指定成員 1 位" in old
        assert "從未授權過" in _authz.chat_state_line(store, "group", "Cnew")

    def test_unauthorized_notice_carries_the_group_history(self):
        import asyncio
        store, _ = _store({"unauthorized_notify": "telegram:1", "whitelist": {"groups": ["Cold"]}})
        store.mark_chat_left("group", "Cold")
        sent = AsyncMock()
        with patch.object(_notify, "_platform_sender", return_value=sent), \
                patch("gateway.run._gateway_runner_ref", return_value=None, create=True):
            asyncio.run(_notify.notify_unauthorized(store, None, source_type="group", source_id="Cold",
                                                    display="家族旅遊"))
        assert "先前授權過" in sent.await_args.args[3]

    def test_tool_card_goes_to_the_gateway_loop(self):
        import asyncio
        store, _ = _store({"admins": ["Uboss"]})
        req = store.create_request({"action": "add", "scope": "dm", "chat_id": "Ux", "origin": "agent_tool"})
        loop = asyncio.new_event_loop()
        try:
            with patch.object(_authz, "_main_loop", loop), \
                    patch.object(_authz, "deliver", AsyncMock(return_value=["web"])) as deliver, \
                    patch("asyncio.run_coroutine_threadsafe") as schedule:
                channels = _authz.deliver_soon(store, req)
            schedule.assert_called_once()
            assert schedule.call_args.args[1] is loop
            schedule.call_args.args[0].close()
            assert channels == ["web", "line"]
        finally:
            loop.close()
