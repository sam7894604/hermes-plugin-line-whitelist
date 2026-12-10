"""Authorization-change requests: every change that does not come from an approval channel waits for an
admin to confirm it on one.

Approval channels (``WhitelistStore.approval_channels``):

* ``web``      — the Dashboard (always on; its settings choose the other channels).
* ``line``     — the admin's own 1:1 chat with the bot: a card with ✅ 確認 / ❌ 拒絕 postback buttons.
* ``telegram`` / ``discord`` — a card with the same two buttons, sent to the platform's whitelist admins.

What has to be confirmed: the in-group admin commands (授權本群 / 授權 @成員 / 取消授權 … / 開放全員) and every
mutating ``line_whitelist`` tool call. The tool runs inside a model turn whose context can carry text other
people wrote (group chatter, quoted messages, documents), so "the caller is an admin" is not proof the admin
asked for it; a human tap on a separate channel is. Changes made directly on a channel (Telegram panel,
Dashboard) are already that tap and apply at once.

A request is stored in the state file (``authz_requests``), lives 24 hours, and is settled exactly once:
the first ✅/❌ on any channel wins and the other cards answer "已處理".
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

POSTBACK_ACTION = "authz"
# No import of whitelist_store here: the dashboard process loads this file on its own (by path), so it only
# ever talks to the store instance it is handed.
WhitelistStore = Any


class ApplyError(Exception):
    """A confirmed change that can no longer be applied (the message says why, in Chinese)."""
_ENV = {"group": "LINE_ALLOWED_GROUPS", "room": "LINE_ALLOWED_ROOMS", "dm": "LINE_ALLOWED_USERS"}
_SCOPE_WORD = {"group": "群組", "room": "聊天室", "dm": "私訊使用者"}
_CHANNEL_WORD = {"web": "Web console", "line": "LINE 私訊", "telegram": "Telegram", "discord": "Discord"}
_ORIGIN_WORD = {"group_command": "LINE 群內指令", "agent_tool": "助理工具（模型在對話中呼叫）"}

_main_loop: Optional[asyncio.AbstractEventLoop] = None


def set_main_loop(loop: asyncio.AbstractEventLoop) -> None:
    """The gateway loop (set by the LINE adapter on connect) — where cards are sent from."""
    global _main_loop
    _main_loop = loop


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _sync_line_env() -> None:
    """Pick up ``.env`` edits to LINE_ALLOWED_* (see ``platforms/line/env_overlay.py``), if it is loaded."""
    for name, mod in list(sys.modules.items()):
        if name.endswith("env_overlay") and "line" in name and hasattr(mod, "sync"):
            try:
                mod.sync()
            except Exception:
                pass
            return


def env_ids(scope: str) -> List[str]:
    _sync_line_env()
    return [p.strip() for p in (os.getenv(_ENV.get(scope, ""), "") or "").split(",") if p.strip()]


def _authorized(store: WhitelistStore, scope: str, chat_id: str) -> bool:
    return chat_id in env_ids(scope) or store.is_allowed(scope, chat_id)


def _when(ts: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d", time.localtime(float(ts)))
    except (TypeError, ValueError):
        return "?"


def _member_label(store: WhitelistStore, req: Dict[str, Any], uid: str) -> str:
    names = req.get("names") or {}
    if names.get(uid):
        return str(names[uid])
    scope, chat_id = req.get("scope", ""), req.get("chat_id", "")
    if scope in ("group", "room"):
        meta = store._chat_meta(scope, chat_id)
        known = store.known_members(scope, chat_id)
        name = (meta.get("member_names") or {}).get(uid) or (known.get(uid) or {}).get("name")
        if name:
            return str(name)
    return uid[:10] + "…"


def chat_state_line(store: WhitelistStore, scope: str, chat_id: str) -> str:
    """One line on where this chat stands now — the context an admin needs before saying yes (is this the
    group I authorized before, and was it restricted?)."""
    if scope == "dm":
        if store.is_allowed("dm", chat_id):
            return "目前：已可私訊"
        chats = store.chats_with_member(chat_id)
        where = "、".join(c["name"] or c["id"][:10] + "…" for c in chats)
        return "目前：沒有私訊權限" + (f"（已在群組：{where}）" if where else "")
    meta = store._chat_meta(scope, chat_id)
    mode = store.chat_mode(scope, chat_id)
    members = store.chat_members(scope, chat_id)
    mode_text = f"只限指定成員 {len(members)} 位" if mode == "members" else "全員可對話"
    if chat_id in env_ids(scope):
        return f"目前：已授權（環境變數），{mode_text}"
    if store.is_allowed(scope, chat_id):
        return f"目前：已授權，{mode_text}"
    if meta.get("left_at"):
        return (f"目前：未授權。先前授權過，機器人在 {_when(meta['left_at'])} 離開；"
                f"核准後恢復為「{mode_text}」")
    if meta.get("added_at"):
        return f"目前：未授權（先前授權過，已被取消），核准後為「{mode_text}」"
    return "目前：未授權，這是從未授權過的新群組"


def action_line(store: WhitelistStore, req: Dict[str, Any]) -> str:
    action, scope, chat_id = req.get("action"), req.get("scope", ""), req.get("chat_id", "")
    who = "、".join("@" + _member_label(store, req, u) for u in req.get("user_ids") or [])
    if action == "grant_chat":
        return "授權本群，並改為「全員可對話」"
    if action == "open_chat":
        return "改為「全員可對話」"
    if action in ("revoke_chat", "remove"):
        return f"取消{_SCOPE_WORD.get(scope, '')}授權"
    if action == "grant_members":
        after = list(dict.fromkeys([*store.chat_members(scope, chat_id), *(req.get("user_ids") or [])]))
        names = "、".join(_member_label(store, req, u) for u in after)
        return f"改為「只限指定成員」並加入 {who}；之後名單共 {len(after)} 位：{names}"
    if action == "revoke_members":
        left = [u for u in store.chat_members(scope, chat_id) if u not in (req.get("user_ids") or [])]
        tail = f"；之後剩 {len(left)} 位" if left else "；之後名單是空的，只剩管理員能用"
        return f"從指定成員移除 {who}{tail}"
    if action == "add":
        return f"加入{_SCOPE_WORD.get(scope, '')}白名單"
    return str(action)


def _state_short(store: WhitelistStore, scope: str, chat_id: str, req: Dict[str, Any]) -> str:
    """Where the chat stands now, in a few words (the "before" side of a change)."""
    if scope == "dm":
        return "可以私訊" if _authorized(store, "dm", chat_id) else "沒有私訊權限"
    if not _authorized(store, scope, chat_id):
        return "未授權"
    return _mode_text(store, req, store.chat_mode(scope, chat_id), store.chat_members(scope, chat_id))


def _mode_text(store: WhitelistStore, req: Dict[str, Any], mode: str, members: List[str]) -> str:
    if mode != "members":
        return "全員可對話"
    if not members:
        return "只限指定成員：（空，只剩管理員）"
    return f"只限指定成員 {len(members)} 位：" + "、".join(_member_label(store, req, u) for u in members)


def change_diff(store: WhitelistStore, req: Dict[str, Any]) -> Dict[str, str]:
    """``{"before", "after", "warning"}`` for a request card: the chat as it is now, as it will be once
    confirmed, and the one risk worth reading twice (an emptied member list, a change the agent asked for)."""
    action, scope, chat_id = req.get("action"), req.get("scope", ""), req.get("chat_id", "")
    ids = [u for u in (req.get("user_ids") or []) if u]
    before = _state_short(store, scope, chat_id, req)
    members = store.chat_members(scope, chat_id) if scope in ("group", "room") else []
    warning = ""
    if action == "add":
        after = "可以私訊" if scope == "dm" else (
            "已授權，" + _mode_text(store, req, store.chat_mode(scope, chat_id), members))
    elif action == "grant_chat":
        after = "已授權，全員可對話"
    elif action == "open_chat":
        after = "全員可對話"
    elif action in ("revoke_chat", "remove"):
        after = "沒有私訊權限" if scope == "dm" else "未授權（模式與成員名單一併清除）"
    elif action == "grant_members":
        after = _mode_text(store, req, "members", list(dict.fromkeys([*members, *ids])))
    elif action == "revoke_members":
        left = [u for u in members if u not in ids]
        after = _mode_text(store, req, store.chat_mode(scope, chat_id), left)
        if not left and store.chat_mode(scope, chat_id) == "members":
            warning = "名單會變空，之後只有管理員能在這裡使用助理。"
    else:
        after = action_line(store, req)
    if req.get("origin") == "agent_tool":
        warning = (warning + " " if warning else "") + (
            "這是助理在對話中自己呼叫的工具，對話內容可能夾帶別人寫的字。不是你要的就按拒絕。")
    return {"before": before, "after": after, "warning": warning}


def card_channels(store: WhitelistStore) -> List[str]:
    """The channels a new request's card goes to (``web`` always lists it)."""
    return ["web", *[p for p in store.APPROVAL_PLATFORMS if store.channel_enabled(p) and platform_targets(store, p)]]


def describe(store: WhitelistStore, req: Dict[str, Any]) -> str:
    scope, chat_id = req.get("scope", ""), req.get("chat_id", "")
    name = req.get("chat_name") or ""
    lines = [
        f"🔐 LINE 授權變更 #{req.get('id', '')}",
        f"{_SCOPE_WORD.get(scope, scope)}：{name + ' ' if name else ''}({chat_id})",
        f"變更：{action_line(store, req)}",
        chat_state_line(store, scope, chat_id),
        f"來源：{_ORIGIN_WORD.get(req.get('origin', ''), req.get('origin', ''))}"
        + (f"，{req['requested_by_name']}" if req.get("requested_by_name") else ""),
    ]
    if req.get("note"):
        lines.append(f"備註：{req['note']}")
    lines.append("24 小時內有效。不是你發起的就按拒絕。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# applying a confirmed request
# ---------------------------------------------------------------------------
def apply(store: WhitelistStore, req: Dict[str, Any], actor: str) -> str:
    """Perform the change. Returns the outcome in one line; raises WhitelistError when it cannot apply."""
    action, scope, chat_id = req.get("action"), req.get("scope", ""), req.get("chat_id", "")
    ids = [u for u in (req.get("user_ids") or []) if u]
    env_listed = chat_id in env_ids(scope)

    def ensure_listed() -> None:
        if not (env_listed or store.is_allowed(scope, chat_id)):
            store.add(scope, chat_id, added_by=actor, name=req.get("chat_name") or "", note=req.get("note") or "")

    if action == "add":
        ensure_listed()
        return "✅ 已加入白名單。" if scope == "dm" else "✅ 已授權，" + chat_state_line(store, scope, chat_id)[3:]
    if action == "grant_chat":
        ensure_listed()
        store.open_chat(scope, chat_id)
        return "✅ 已授權本群：群組內所有人都可以 @機器人 對話。"
    if action == "open_chat":
        if not (env_listed or store.is_allowed(scope, chat_id)):
            raise ApplyError("這個群組已不在白名單，沒有套用")
        store.open_chat(scope, chat_id)
        return "✅ 已改為全員可對話。"
    if action in ("revoke_chat", "remove"):
        if env_listed:
            raise ApplyError("這個來源是環境變數授權的，請從設定移除後重啟")
        if not store.remove(scope, chat_id):
            return "原本就沒有授權，沒有變更。"
        return "✅ 已取消授權。"
    if action == "grant_members":
        ensure_listed()
        members = store.add_chat_members(scope, chat_id, ids, added_by=actor, names=req.get("names") or None)
        return f"✅ 已改為只限指定成員，名單共 {len(members)} 位（管理員一律可對話）。"
    if action == "revoke_members":
        remaining = store.remove_chat_members(scope, chat_id, ids)
        if store.chat_mode(scope, chat_id) == "members" and not remaining:
            return "✅ 已移除。⚠️ 名單已經空了，現在只有管理員能用。"
        return f"✅ 已移除，名單剩 {len(remaining)} 位。"
    raise ApplyError(f"不認得的變更：{action}")


def decide(store: WhitelistStore, request_id: str, approve: bool, *, actor: str,
           channel: str) -> Tuple[bool, str]:
    """Settle a request from ``channel`` (the caller has already checked ``actor`` is that channel's admin).

    Returns ``(applied_or_rejected, message)``; ``False`` when it was not pending any more or the channel is
    switched off."""
    if not store.channel_enabled(channel):
        return False, f"{_CHANNEL_WORD.get(channel, channel)} 目前沒有開放確認授權變更。"
    req = store.get_request(request_id)
    if req is None:
        return False, "找不到這筆申請。"
    claimed = store.settle_request(request_id, "approved" if approve else "rejected",
                                   actor=actor, channel=channel)
    if claimed is None:
        status = (store.get_request(request_id) or {}).get("status")
        word = {"approved": "已被確認", "rejected": "已被拒絕", "expired": "已過期"}.get(status, "已處理")
        return False, f"這筆申請{word}，沒有變更。"
    if not approve:
        logger.info("LINE authz request %s rejected by %s via %s", request_id, actor, channel)
        return True, f"❌ 已拒絕 #{request_id}：{action_line(store, claimed)}"
    # The request row is this change's audit entry; the store's own audit log stays quiet while applying it.
    acting = getattr(store, "acting", None)
    scope_ctx = acting(channel, actor, quiet=True) if callable(acting) else contextlib.nullcontext()
    try:
        with scope_ctx:
            result = apply(store, claimed, f"{channel}:{actor}")
    except Exception as exc:
        result = f"⚠️ 套用失敗：{exc}"
        logger.warning("LINE authz request %s failed to apply: %s", request_id, exc)
    store.note_request_result(request_id, result)
    logger.info("LINE authz request %s approved by %s via %s: %s", request_id, actor, channel, result)
    return True, f"#{request_id} {result}"


# ---------------------------------------------------------------------------
# delivering the confirmation cards
# ---------------------------------------------------------------------------
def _runner_adapter(platform_name: str):
    try:
        from gateway.config import Platform
        from gateway.run import _gateway_runner_ref

        runner = _gateway_runner_ref()
        return runner.adapters.get(Platform(platform_name)) if runner is not None else None
    except Exception:
        return None


def platform_targets(store: WhitelistStore, platform: str, config: Any = None) -> List[str]:
    """Where LINE authorization cards go on ``platform``. One rule for every platform:

    1. the platform's card admins (``card_admins.<platform>``; on LINE also ``admins``), each in their own
       1:1 chat with the bot;
    2. the ``unauthorized_notify`` target, when it is on this platform.

    When neither names anybody, the platform gets no card. Hermes' home channel is deliberately NOT a
    fallback: a card there shows the group name and ids to whoever is in that chat, and nobody in it can
    press the buttons unless they are a card admin anyway. ``config`` is accepted for API compatibility.
    """
    ids = list(store.card_admins().get(platform, []))
    if platform == "line":
        ids += store._as_list(store._line_config().get("admins"))
    notify = str(store._line_config().get("unauthorized_notify") or "")
    if notify.startswith(platform + ":"):
        ids.append(notify.split(":", 1)[1])
    ids = [str(i).strip() for i in ids if str(i).strip()]
    return list(dict.fromkeys(ids))


async def broadcast(store: WhitelistStore, method: str, *args: Any, line_adapter: Any = None,
                    config: Any = None, **kwargs: Any) -> List[str]:
    """Call ``adapter.<method>(target, *args, **kwargs)`` for every target of every platform ticked in
    ``approval_channels`` (see :func:`platform_targets`). Platforms whose adapter lacks ``method`` are
    skipped. Returns the platforms where at least one card went out."""
    reached: List[str] = []
    for platform in store.APPROVAL_PLATFORMS:
        if not store.channel_enabled(platform):
            continue
        adapter = line_adapter if (platform == "line" and line_adapter is not None) else _runner_adapter(platform)
        sender = getattr(adapter, method, None)
        if sender is None:
            continue
        sent = False
        for target in platform_targets(store, platform, config):
            try:
                res = await sender(target, *args, **kwargs)
                sent = sent or bool(getattr(res, "success", res))
            except Exception:
                logger.warning("LINE card %s to %s:%s failed", method, platform, target, exc_info=True)
        if sent:
            reached.append(platform)
    return reached


async def deliver(store: WhitelistStore, req: Dict[str, Any], *, line_adapter: Any = None) -> List[str]:
    """Send the confirmation card to every enabled, configured channel. Returns the channels reached
    (``web`` always: the request is listed there)."""
    return ["web", *await broadcast(store, "send_authz_request", req["id"], describe(store, req),
                                    line_adapter=line_adapter)]


def deliver_soon(store: WhitelistStore, req: Dict[str, Any]) -> List[str]:
    """Fire-and-forget :func:`deliver` from sync code (the agent tool). Returns the channels that WILL be
    tried — a best guess, since the sends run on the gateway loop."""
    loop = _main_loop
    if loop is None or loop.is_closed():
        return ["web"]
    try:
        asyncio.run_coroutine_threadsafe(deliver(store, req), loop)
    except Exception:
        logger.warning("LINE authz: could not schedule card delivery", exc_info=True)
        return ["web"]
    return card_channels(store)


def channels_text(channels: List[str]) -> str:
    return "、".join(_CHANNEL_WORD.get(c, c) for c in channels)
