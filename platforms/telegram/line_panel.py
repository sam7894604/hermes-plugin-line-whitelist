"""LINE authorization panel for Telegram — views and button actions, independent of python-telegram-bot.

``/line`` (or the 📋 button on the whitelist decision card) opens an overview of the LINE groups/rooms
that are authorized or waiting for approval. Tapping one shows its mode (everyone / listed members only)
and a checklist of the members the LINE adapter has seen join or speak; each tap applies at once and the
card is re-rendered in place.

Every button carries ``lwp:<op>:...`` callback data. Telegram caps it at 64 bytes, which fits a LINE chat
id (33 chars) but not a chat id plus a user id, so a member is named by the first ``_UID_PREFIX``
characters of their userId and resolved against that chat's members/known members when tapped. Nothing
is kept between taps, so a card still works after a restart; a prefix that no longer resolves to exactly
one member asks for a refresh instead of guessing.

⛔ 已忽略 (on the overview, shown when anything is ignored) lists ignored groups/rooms/DM users; ↩️ forgets the
ignore so the source's next message notifies again.

Changes that silence people ask first: the first member ticked while the chat is open to everyone (it
becomes members-only), switching to members-only with nobody listed, and revoking the chat (from its
page or the overview's 🗑, which ignores a pending one instead). Every screen has ✖ 關閉.
"""
from __future__ import annotations

import html
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

PREFIX = "lwp:"
OPEN_NEW = PREFIX + "n"  # the decision card's 📋 button: post the panel as a new message (adapter-handled)
CLOSE = PREFIX + "c"     # ✖ 關閉: delete the panel message (adapter-handled)
_PAGE = 8
_UID_PREFIX = 12
_NAME_MAX = 24
_SCOPE_CODE = {"group": "g", "room": "r"}
_CODE_SCOPE = {v: k for k, v in _SCOPE_CODE.items()}
_LIST_KEY = {"group": "groups", "room": "rooms"}
_ENV = {"group": "LINE_ALLOWED_GROUPS", "room": "LINE_ALLOWED_ROOMS"}
_ICON = {"group": "👥", "room": "💬"}
_IGN_CODE = {"group": "g", "room": "r", "dm": "u"}  # the ignored list also holds DM users
_IGN_SCOPE = {v: k for k, v in _IGN_CODE.items()}
_IGN_ICON = {**_ICON, "dm": "👤"}

Button = Tuple[str, str]  # (label, callback_data)


@dataclass
class View:
    text: str  # Telegram HTML
    rows: List[List[Button]] = field(default_factory=list)
    toast: str = ""


# ---------------------------------------------------------------------------
# data helpers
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


def _env_ids(scope: str) -> List[str]:
    _sync_line_env()
    return [p.strip() for p in (os.getenv(_ENV[scope], "") or "").split(",") if p.strip()]


def _store_ids(store, scope: str) -> List[str]:
    raw = store.list(scope).get(_LIST_KEY[scope]) or []
    return [str(x.get("id") if isinstance(x, dict) else x) for x in raw]


def _store_ids_users(store) -> List[str]:
    raw = store.list("dm").get("users") or []
    return [str(x.get("id") if isinstance(x, dict) else x) for x in raw]


def _meta_entry(store, scope: str, chat_id: str) -> Dict[str, Any]:
    entry = (store.list(scope).get("meta") or {}).get(_LIST_KEY[scope], {}).get(chat_id)
    return entry if isinstance(entry, dict) else {}


def _pending(store) -> List[Dict[str, Any]]:
    return [p for p in store.list_pending() if p.get("source_type") in _SCOPE_CODE]


def _chat_name(store, scope: str, chat_id: str) -> str:
    name = _meta_entry(store, scope, chat_id).get("name")
    if not name:
        name = next((p.get("name") for p in _pending(store) if p.get("id") == chat_id), "")
    return str(name or "")


def _short(text: str, limit: int = _NAME_MAX) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _label_for(name: str, chat_id: str) -> str:
    return _short(name) if name else chat_id[:10] + "…"


def _authorized_source(store, scope: str, chat_id: str) -> Optional[str]:
    """``"env"`` / ``"store"`` when the chat is authorized, else None."""
    if chat_id in _env_ids(scope):
        return "env"
    if chat_id in _store_ids(store, scope):
        return "store"
    return None


def _member_rows(store, scope: str, chat_id: str) -> List[Dict[str, Any]]:
    """Listed members first (in list order), then other known members, newest first."""
    members = store.chat_members(scope, chat_id)
    known = store.known_members(scope, chat_id)
    names = _meta_entry(store, scope, chat_id).get("member_names") or {}
    rows = [{"id": m, "name": names.get(m) or (known.get(m) or {}).get("name", ""), "member": True}
            for m in members]
    others = sorted(((uid, row) for uid, row in known.items() if uid not in members),
                    key=lambda kv: -(float((kv[1] or {}).get("seen_at") or 0)))
    rows += [{"id": uid, "name": (row or {}).get("name", ""), "member": False} for uid, row in others]
    return rows


def _resolve_member(store, scope: str, chat_id: str, prefix: str) -> Optional[Dict[str, Any]]:
    hits = [r for r in _member_rows(store, scope, chat_id) if r["id"].startswith(prefix)]
    return hits[0] if len(hits) == 1 else None


def _cb(*parts: Any) -> str:
    data = PREFIX + ":".join(str(p) for p in parts)
    assert len(data.encode()) <= 64, data
    return data


def _pager(rows: List[List[Button]], page: int, pages: int, make) -> None:
    if pages <= 1:
        return
    nav: List[Button] = []
    if page > 0:
        nav.append(("◀ 上一頁", make(page - 1)))
    nav.append((f"{page + 1}/{pages}", make(page)))
    if page < pages - 1:
        nav.append(("下一頁 ▶", make(page + 1)))
    rows.append(nav)


# ---------------------------------------------------------------------------
# views
# ---------------------------------------------------------------------------
def overview(store, page: int = 0, notice: str = "") -> View:
    entries: List[Tuple[str, str, str, bool]] = []  # (scope, chat_id, label, deletable)
    for scope in ("group", "room"):
        seen = set()
        env = set(_env_ids(scope))
        for chat_id in _env_ids(scope) + _store_ids(store, scope):
            if chat_id in seen:
                continue
            seen.add(chat_id)
            if store.chat_mode(scope, chat_id) == "members":
                count = len(store.chat_members(scope, chat_id))
                badge = f"🔒 指定 {count} 人" if count else "⚠️ 只剩管理員"
            else:
                badge = "全員"
            name = _label_for(_chat_name(store, scope, chat_id), chat_id)
            entries.append((scope, chat_id, f"{_ICON[scope]} {name} · {badge}", chat_id not in env))
    authorized = len(entries)
    for p in _pending(store):
        name = _label_for(p.get("name") or "", p["id"])
        entries.append((p["source_type"], p["id"], f"⏳ {name}（待核准）", True))

    users = len(_store_ids_users(store))
    lines = ["<b>LINE 授權面板</b>", f"已授權群組／聊天室：{authorized}　待核准：{len(entries) - authorized}"
             f"　私訊用戶：{users}"]
    if notice:
        lines.insert(1, html.escape(notice))
    if not entries:
        lines.append("\n目前沒有已授權或待核准的群組。")
    else:
        lines.append("\n點群組查看與調整授權；🗑 刪除（會先確認）：")

    pages = max(1, -(-len(entries) // _PAGE))
    page = min(max(page, 0), pages - 1)
    rows: List[List[Button]] = []
    for scope, chat_id, label, deletable in entries[page * _PAGE:(page + 1) * _PAGE]:
        row: List[Button] = [(label, _cb("v", _SCOPE_CODE[scope], chat_id, 0))]
        if deletable:
            row.append(("🗑", _cb("d", _SCOPE_CODE[scope], chat_id)))
        rows.append(row)
    _pager(rows, page, pages, lambda p: _cb("o", p))
    ignored = _ignored(store)
    if ignored:
        rows.append([(f"⛔ 已忽略（{len(ignored)}）", _cb("g", 0))])
    rows.append([("🔄 重新整理", _cb("o", page)), ("✖ 關閉", CLOSE)])
    return View("\n".join(lines), rows)


def _ignored(store) -> List[Dict[str, Any]]:
    lister = getattr(store, "list_ignored", None)
    return [r for r in (lister() if lister else []) if r.get("source_type") in _IGN_CODE]


def ignored_view(store, page: int = 0, notice: str = "") -> View:
    """Sources an admin ignored. ↩️ forgets the decision: the next message notifies again."""
    rows_data = _ignored(store)
    lines = ["<b>已忽略的來源</b>"]
    if notice:
        lines.append(html.escape(notice))
    lines.append("點 ↩️ 取消忽略：它下次傳訊息時會再通知你核准。" if rows_data else "目前沒有忽略任何來源。")
    pages = max(1, -(-len(rows_data) // _PAGE))
    page = min(max(page, 0), pages - 1)
    rows: List[List[Button]] = []
    for r in rows_data[page * _PAGE:(page + 1) * _PAGE]:
        scope = r["source_type"]
        label = f"↩️ {_IGN_ICON[scope]} {_label_for(r.get('name') or '', r['id'])}"
        rows.append([(label, _cb("U", _IGN_CODE[scope], r["id"]))])
    _pager(rows, page, pages, lambda p: _cb("g", p))
    rows.append([("← 返回總覽", _cb("o", 0)), ("✖ 關閉", CLOSE)])
    return View("\n".join(lines), rows)


def chat_view(store, scope: str, chat_id: str, page: int = 0, notice: str = "") -> View:
    s = _SCOPE_CODE[scope]
    source = _authorized_source(store, scope, chat_id)
    name = _chat_name(store, scope, chat_id)
    head = [f"<b>{_ICON[scope]} {html.escape(name or '（未命名）')}</b>", f"<code>{html.escape(chat_id)}</code>"]
    if notice:
        head.append(html.escape(notice))

    if source is None:
        pending = any(p.get("id") == chat_id for p in _pending(store))
        if not pending:
            return overview(store, notice=notice or "這個群組已不在白名單或待核准清單中。")
        meta = _meta_entry(store, scope, chat_id)
        restricted = store.chat_mode(scope, chat_id) == "members"
        restore = f"恢復只限指定成員 {len(store.chat_members(scope, chat_id))} 位" if restricted else "全員可對話"
        if meta.get("left_at"):
            when = time.strftime("%Y-%m-%d", time.localtime(float(meta["left_at"])))
            head.append(f"\n狀態：⏳ 待核准\n先前授權過，機器人在 {when} 離開；核准後{restore}")
        elif meta.get("added_at"):
            head.append(f"\n狀態：⏳ 待核准\n先前授權過（已被取消）；核准後{restore}")
        else:
            head.append("\n狀態：⏳ 待核准\n⚠️ 從未授權過的新群組（同名不代表是同一個群）")
        return View("\n".join(head), [
            [(f"✅ 核准（{restore}）", _cb("p", s, chat_id)), ("⛔ 忽略", _cb("i", s, chat_id))],
            [("← 返回總覽", _cb("o", 0)), ("✖ 關閉", CLOSE)],
        ])

    mode = store.chat_mode(scope, chat_id)
    members = store.chat_members(scope, chat_id)
    origin = "（環境變數授權）" if source == "env" else ""
    if mode == "members":
        state = f"🔒 只限指定成員（{len(members)} 人）＋管理員"
        if not members:
            state += "\n⚠️ 名單是空的：目前只有管理員能對話"
    else:
        state = "✅ 全員可對話"
    head.append(f"\n狀態：已授權{origin}\n模式：{state}")

    member_rows = _member_rows(store, scope, chat_id)
    if member_rows:
        head.append("\n勾選允許對話的成員（點一下切換）：")
    else:
        head.append("\n還沒有記錄到成員。成員入群或在群裡發言後會出現在這裡；"
                    "也可在 LINE 群裡用「@bot 授權 @成員」。")

    pages = max(1, -(-len(member_rows) // _PAGE))
    page = min(max(page, 0), pages - 1)
    rows: List[List[Button]] = []
    for r in member_rows[page * _PAGE:(page + 1) * _PAGE]:
        mark = "✅" if (r["member"] and mode == "members") else ("☑️" if r["member"] else "⬜")
        label = f"{mark} {_short(r['name']) if r['name'] else r['id'][:10] + '…'}"
        rows.append([(label, _cb("t", s, chat_id, r["id"][:_UID_PREFIX], page))])
    _pager(rows, page, pages, lambda p: _cb("v", s, chat_id, p))

    if mode == "members":
        rows.append([("🔓 改回全員可對話", _cb("a", s, chat_id))])
    else:
        rows.append([("🔒 只限指定成員", _cb("m", s, chat_id))])
    nav: List[Button] = [("← 返回總覽", _cb("o", 0)), ("🔄", _cb("v", s, chat_id, page))]
    if source == "store":
        nav.insert(1, ("🗑 取消授權", _cb("x", s, chat_id)))
    rows.append(nav)
    rows.append([("✖ 關閉", CLOSE)])
    if mode != "members" and any(r["member"] for r in member_rows):
        head.append("（☑️ 是先前名單上的人；切回「只限指定成員」時生效）")
    return View("\n".join(head), rows)


def _confirm(store, scope: str, chat_id: str, question: str, yes: str, yes_data: str,
             cancel_data: Optional[str] = None) -> View:
    name = _chat_name(store, scope, chat_id) or chat_id
    return View(f"<b>{_ICON[scope]} {html.escape(name)}</b>\n\n{html.escape(question)}", [
        [(yes, yes_data), ("取消", cancel_data or _cb("v", _SCOPE_CODE[scope], chat_id, 0))],
    ])


# ---------------------------------------------------------------------------
# button dispatch
# ---------------------------------------------------------------------------
def handle(store, data: str, *, actor: str) -> View:
    """Apply one ``lwp:`` tap and return the view to show next. Never raises on bad input."""
    parts = data[len(PREFIX):].split(":") if data.startswith(PREFIX) else []
    op = parts[0] if parts else ""
    if op == "o":
        return overview(store, _int(parts, 1))
    if op == "g":
        return ignored_view(store, _int(parts, 1))
    if op == "U":
        if len(parts) < 3 or parts[1] not in _IGN_SCOPE:
            return overview(store, notice="按鈕資料無效，已回到總覽。")
        undone = getattr(store, "unignore", lambda _id: False)(parts[2])
        notice = "↩️ 已取消忽略：下次它傳訊息時會再通知你。" if undone else "這筆已經不在忽略清單。"
        return _with_toast(ignored_view(store, notice=notice), "已取消忽略" if undone else "已變更")
    if len(parts) < 3 or parts[1] not in _CODE_SCOPE:
        return overview(store, notice="按鈕資料無效，已回到總覽。")
    scope, chat_id = _CODE_SCOPE[parts[1]], parts[2]
    s = parts[1]
    authorized = _authorized_source(store, scope, chat_id)

    if op == "v":
        return chat_view(store, scope, chat_id, _int(parts, 3))
    if op == "d":  # 🗑 on the overview: ask, and come back to the overview on cancel
        back = _cb("o", 0)
        if authorized == "store":
            return _confirm(store, scope, chat_id, "從白名單刪除這個群組？刪除後 bot 不會再回應它（成員名單設定一併清除）。",
                            "確定刪除", _cb("X", s, chat_id), back)
        if authorized is None and any(p.get("id") == chat_id for p in _pending(store)):
            return _confirm(store, scope, chat_id, "忽略這個待核准群組？之後它再傳訊息也不會再通知你。",
                            "確定忽略", _cb("i", s, chat_id), back)
        notice = "這個群組是環境變數授權的，請改 env。" if authorized == "env" else "這個群組已不在清單中。"
        return overview(store, notice=notice)
    if op in ("p", "i") and authorized is not None:  # a stale ⏳ button for a chat approved meanwhile
        return _with_toast(chat_view(store, scope, chat_id, notice="這個群組已經在白名單中。"), "已授權")
    if op == "p":
        res = store.approve_pending(chat_id, added_by=actor)
        if isinstance(res, dict) and res.get("approved"):
            return _with_toast(chat_view(store, scope, chat_id, notice="✅ 已核准"), "已核准")
        return _with_toast(overview(store, notice="核准失敗：這筆已不在待核准清單。"), "核准失敗")
    if op == "i":
        store.ignore_pending(chat_id)
        return _with_toast(overview(store, notice="已忽略。"), "已忽略")

    if authorized is None:
        return _with_toast(overview(store, notice="這個群組已不在白名單中。"), "未授權")

    if op == "a":
        store.open_chat(scope, chat_id)
        return _with_toast(chat_view(store, scope, chat_id, notice="✅ 已改回全員可對話"), "全員可對話")
    if op in ("m", "M"):
        if op == "m" and not store.chat_members(scope, chat_id):
            return _confirm(store, scope, chat_id,
                            "名單目前是空的。改成「只限指定成員」後，只有管理員能對話，其他人都會被擋。確定嗎？",
                            "確定改為只限成員", _cb("M", s, chat_id))
        store.add_chat_members(scope, chat_id, [], added_by=actor)
        return _with_toast(chat_view(store, scope, chat_id, notice="🔒 已改為只限指定成員"), "只限指定成員")
    if op in ("t", "T") and len(parts) >= 4:
        row = _resolve_member(store, scope, chat_id, parts[3])
        if row is None:
            return _with_toast(chat_view(store, scope, chat_id, notice="找不到這位成員（清單已變更），已重新整理。"),
                               "清單已變更")
        label = row["name"] or row["id"]
        page = _int(parts, 4)
        mode = store.chat_mode(scope, chat_id)
        if mode == "members" and row["member"]:
            store.remove_chat_members(scope, chat_id, [row["id"]])
            return _with_toast(chat_view(store, scope, chat_id, page), f"已移除 {label}")
        if mode != "members" and op == "t":
            listed = [r["name"] or r["id"][:10] for r in _member_rows(store, scope, chat_id) if r["member"]]
            who = "、".join(dict.fromkeys([*listed, label]))
            return _confirm(store, scope, chat_id,
                            f"這個群組目前全員可對話。勾選後會改成只限指定成員：只有 {who} 和管理員能對話。確定嗎？",
                            "確定", _cb("T", s, chat_id, parts[3], page))
        names = {row["id"]: row["name"]} if row["name"] else None
        store.add_chat_members(scope, chat_id, [row["id"]], added_by=actor, names=names)
        return _with_toast(chat_view(store, scope, chat_id, page), f"已加入 {label}")
    if op == "x":
        if authorized == "env":
            return _with_toast(chat_view(store, scope, chat_id, notice="這個群組是環境變數授權的，請改 env。"),
                               "無法取消")
        return _confirm(store, scope, chat_id, "取消授權後，bot 不會再回應這個群組。確定嗎？",
                        "確定取消授權", _cb("X", s, chat_id))
    if op == "X":
        if authorized == "env":
            return chat_view(store, scope, chat_id, notice="這個群組是環境變數授權的，請改 env。")
        store.remove(scope, chat_id)
        return _with_toast(overview(store, notice="🗑 已從白名單刪除。"), "已刪除")
    return overview(store, notice="未知的操作，已回到總覽。")


def _with_toast(view: View, toast: str) -> View:
    view.toast = toast
    return view


def _int(parts: List[str], i: int) -> int:
    try:
        return int(parts[i])
    except (IndexError, ValueError):
        return 0
