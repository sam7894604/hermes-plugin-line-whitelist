"""Telegram platform override — the LINE whitelist decision card.

Installed at ``$HERMES_HOME/plugins/platforms/telegram/`` it shadows the bundled ``platforms/telegram``
plugin. ``TelegramAdapter`` subclasses upstream's ``plugins.platforms.telegram.adapter`` and adds one
inline-keyboard flow; ``register()`` re-runs upstream's registration with this adapter so the platform
entry stays upstream's.

``send_whitelist_decision`` posts an Approve/Ignore/Skip keyboard whose ``linewl:`` callbacks are
dispatched ahead of upstream's ``_handle_callback_query`` table and drive the LINE override plugin's
``WhitelistStore``. The LINE plugin's ``notify_unauthorized`` picks this card when the notify target is
``telegram:<chat>``.

``/line`` (registered here as a plugin command) and the card's 📋 button open the LINE authorization
panel (``line_panel``): authorized/pending groups, their mode and a member checklist, edited in place
through ``lwp:`` callbacks.
"""
from __future__ import annotations

import html as _html_mod
import importlib
import contextlib
import importlib.util
import logging
import sys
from typing import Any, Dict, Optional

from gateway.platforms.base import SendResult
from plugins.platforms.telegram import adapter as _base

from . import line_panel


def _acting(store: Any, channel: str, actor: str):
    """The LINE store's audit context (records this change under ``channel``); a no-op for older stores."""
    acting = getattr(store, "acting", None)
    return acting(channel, actor) if callable(acting) else contextlib.nullcontext()

logger = logging.getLogger(__name__)


def _not_card_admin_text(user_id: str) -> str:
    """Refusal shown to someone who is not a LINE card admin on Telegram: says who can act, and gives the
    caller's own id so they can ask an admin to add it."""
    return (f"⛔ 只有 LINE 授權的卡片管理員能操作。你的 Telegram ID 是 {user_id or '（未知）'}，"
            "請管理員在 Web console「設定」把它加進 Telegram 卡片管理員。")


def _whitelist_store_class():
    """``WhitelistStore`` from the LINE override plugin: the module the plugin manager already loaded when
    the LINE platform is active in this process (any profile scope), else a path import from the installed
    plugin directory. Raises when neither is available."""
    for name, mod in list(sys.modules.items()):
        if name.startswith("hermes_plugins.platforms__line") and name.endswith(".whitelist_store") and mod is not None:
            cls = getattr(mod, "WhitelistStore", None)
            if cls is not None:
                return cls
    cached = sys.modules.get("hermes_fork_line_whitelist_store")
    if cached is not None:
        return cached.WhitelistStore
    from hermes_constants import get_hermes_home
    path = get_hermes_home() / "plugins" / "platforms" / "line" / "whitelist_store.py"
    spec = importlib.util.spec_from_file_location("hermes_fork_line_whitelist_store", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"LINE whitelist store not installed at {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.modules["hermes_fork_line_whitelist_store"] = mod
    return mod.WhitelistStore


def _authz_module():
    """The LINE plugin's ``authz_requests`` (confirmation requests), from the package that holds the store.
    Only available when the LINE override is loaded in this process (the gateway); raises otherwise."""
    store_mod = _whitelist_store_class().__module__
    if not store_mod.endswith(".whitelist_store"):
        raise ImportError("LINE authz requests need the LINE platform plugin loaded in this process")
    return importlib.import_module(store_mod[: -len(".whitelist_store")] + ".authz_requests")


def _channel_on(store, platform: str) -> bool:
    """Whether the web console lets ``platform`` change LINE authorization (stores without the setting: yes)."""
    checker = getattr(store, "channel_enabled", None)
    return bool(checker(platform)) if checker else True


AUTHZ_PREFIX = "lwr:"  # lwr:<y|n>:<request id> — ✅/❌ on a LINE authorization-change confirmation card


class TelegramAdapter(_base.TelegramAdapter):
    """Upstream's adapter plus the whitelist decision card and its ``linewl:`` callbacks."""

    async def send_whitelist_decision(
        self, chat_id: str, source_type: str, source_id: str, name: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Interactive LINE whitelist-decision card (Approve/Ignore/Skip).

        ``callback_data`` stays well under Telegram's 64-byte limit: ``linewl:<action>:<source_type>:
        <source_id>`` — LINE ids are ~33 ascii chars and contain no colons, so the id is always the final
        field."""
        if not self._bot:
            return SendResult(success=False, error="Not connected")
        try:
            html = _base._html
            who = name or source_id
            kind = {"dm": "私訊", "group": "群組", "room": "聊天室"}.get(str(source_type), str(source_type))
            text = (
                f"🔔 <b>LINE：未授權的{html.escape(kind)}想使用助理</b>\n\n"
                f"名稱：{html.escape(str(who))}\n"
                f"ID：<code>{html.escape(str(source_id))}</code>"
            )
            keyboard = _base.InlineKeyboardMarkup([[
                _base.InlineKeyboardButton("✅ 核准", callback_data=f"linewl:approve:{source_type}:{source_id}"),
                _base.InlineKeyboardButton("⛔ 忽略", callback_data=f"linewl:ignore:{source_type}:{source_id}"),
                _base.InlineKeyboardButton("➖ 略過", callback_data=f"linewl:skip:{source_type}:{source_id}"),
            ], [
                _base.InlineKeyboardButton("📋 授權面板", callback_data=line_panel.OPEN_NEW),
            ]])

            thread_id = self._metadata_thread_id(metadata)
            kwargs: Dict[str, Any] = {
                "chat_id": _base.normalize_telegram_chat_id(chat_id), "text": text,
                "parse_mode": _base.ParseMode.HTML, "reply_markup": keyboard, **self._link_preview_kwargs(),
            }
            reply_to_id = self._reply_to_message_id_for_send(None, metadata, reply_to_mode=self._reply_to_mode)
            kwargs["reply_to_message_id"] = reply_to_id
            kwargs.update(self._thread_kwargs_for_send(
                chat_id, thread_id, metadata, reply_to_message_id=reply_to_id, reply_to_mode=self._reply_to_mode))
            msg = await self._send_message_with_thread_fallback(**kwargs)
            return SendResult(success=True, message_id=str(msg.message_id))
        except Exception as e:
            logger.warning("[%s] send_whitelist_decision failed: %s", self.name, e)
            return SendResult(success=False, error=str(e))

    async def _handle_callback_query(self, update, context) -> None:
        """``linewl:`` buttons are ours; everything else goes to upstream's prefix table."""
        query = getattr(update, "callback_query", None)
        data = getattr(query, "data", None) if query is not None else None
        if isinstance(data, str) and data.startswith("linewl:"):
            self._accept_update()
            await self._handle_line_whitelist_callback(query, data, self._callback_ctx(query))
            return
        if isinstance(data, str) and data.startswith(AUTHZ_PREFIX):
            self._accept_update()
            await self._handle_authz_callback(query, data, self._callback_ctx(query))
            return
        if isinstance(data, str) and data.startswith(line_panel.PREFIX):
            self._accept_update()
            await self._handle_line_panel_callback(query, data, self._callback_ctx(query))
            return
        await super()._handle_callback_query(update, context)

    # -- LINE authorization-change confirmation ------------------------------------------------------
    async def send_authz_request(self, chat_id: str, request_id: str, text: str) -> SendResult:
        """A ✅/❌ card for one queued LINE authorization change (see the LINE plugin's authz_requests)."""
        if not self._bot:
            return SendResult(success=False, error="Not connected")
        try:
            keyboard = _base.InlineKeyboardMarkup([[
                _base.InlineKeyboardButton("✅ 確認", callback_data=f"{AUTHZ_PREFIX}y:{request_id}"),
                _base.InlineKeyboardButton("❌ 拒絕", callback_data=f"{AUTHZ_PREFIX}n:{request_id}"),
            ]])
            msg = await self._bot.send_message(
                chat_id=_base.normalize_telegram_chat_id(chat_id), text=_html_mod.escape(text),
                parse_mode=_base.ParseMode.HTML, reply_markup=keyboard)
            return SendResult(success=True, message_id=str(msg.message_id))
        except Exception as e:
            logger.warning("[%s] send_authz_request failed: %s", self.name, e)
            return SendResult(success=False, error=str(e))

    async def _handle_authz_callback(self, query, data: str, cb: Dict[str, Any]) -> None:
        """``lwr:`` taps: Telegram's callback auth, then whitelist-admin (fail closed), then settle."""
        if not await self._callback_authorized(query, cb, "⛔ You are not authorized."):
            return
        parts = data[len(AUTHZ_PREFIX):].split(":", 1)
        if len(parts) != 2 or parts[0] not in ("y", "n"):
            await query.answer(text="按鈕資料無效")
            return
        caller_id = str(getattr(query.from_user, "id", ""))
        try:
            store = _whitelist_store_class()()
            authz = _authz_module()
            is_admin = store.is_card_admin("telegram", caller_id)
        except Exception:
            logger.warning("LINE authz: whitelist store unavailable", exc_info=True)
            await query.answer(text="Whitelist unavailable.")
            return
        if not is_admin:
            await query.answer(text=_not_card_admin_text(caller_id), show_alert=True)
            return
        try:
            done, outcome = authz.decide(store, parts[1], parts[0] == "y", actor=caller_id, channel="telegram")
        except Exception as exc:
            logger.error("LINE authz decision failed (%s): %s", data, exc)
            await query.answer(text="操作失敗")
            return
        await query.answer(text=outcome[:180])
        try:
            original = getattr(getattr(query, "message", None), "text", "") or ""
            await query.edit_message_text(text=_html_mod.escape(f"{original}\n\n{outcome}"),
                                          parse_mode=_base.ParseMode.HTML, reply_markup=None)
        except Exception as exc:
            logger.debug("LINE authz card edit skipped: %s", exc)

    # -- LINE authorization panel -------------------------------------------------------------------
    @staticmethod
    def _panel_markup(view: "line_panel.View"):
        return _base.InlineKeyboardMarkup([
            [_base.InlineKeyboardButton(label, callback_data=data) for label, data in row]
            for row in view.rows
        ])

    async def send_line_panel(self, chat_id: str, metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        """Post the LINE authorization panel's overview card to ``chat_id``."""
        if not self._bot:
            return SendResult(success=False, error="Not connected")
        try:
            view = line_panel.overview(_whitelist_store_class()())
            thread_id = self._metadata_thread_id(metadata)
            kwargs: Dict[str, Any] = {
                "chat_id": _base.normalize_telegram_chat_id(chat_id), "text": view.text,
                "parse_mode": _base.ParseMode.HTML, "reply_markup": self._panel_markup(view),
                **self._link_preview_kwargs(),
            }
            kwargs.update(self._thread_kwargs_for_send(chat_id, thread_id, metadata, reply_to_message_id=None,
                                                       reply_to_mode=self._reply_to_mode))
            msg = await self._send_message_with_thread_fallback(**kwargs)
            return SendResult(success=True, message_id=str(msg.message_id))
        except Exception as e:
            logger.warning("[%s] send_line_panel failed: %s", self.name, e)
            return SendResult(success=False, error=str(e))

    async def _handle_line_panel_callback(self, query, data: str, cb: Dict[str, Any]) -> None:
        """``lwp:`` taps: Telegram's callback auth, then whitelist-admin (fail closed), then the panel
        applies the tap and the card is redrawn in place."""
        if not await self._callback_authorized(query, cb, "⛔ You are not authorized."):
            return
        if data == line_panel.CLOSE:
            # Changes nothing in the whitelist, so it works even when the LINE store is unavailable.
            await query.answer(text=None)
            try:
                await query.message.delete()
            except Exception as exc:  # e.g. too old to delete: strip the buttons instead
                logger.debug("LINE panel delete failed, collapsing instead: %s", exc)
                try:
                    await query.edit_message_text(text="LINE 授權面板已關閉。", reply_markup=None)
                except Exception:
                    logger.debug("LINE panel collapse failed", exc_info=True)
            return
        caller_id = str(getattr(query.from_user, "id", ""))
        try:
            store = _whitelist_store_class()()
            is_admin = store.is_card_admin("telegram", caller_id)
        except Exception:
            logger.warning("LINE panel: whitelist store unavailable", exc_info=True)
            await query.answer(text="Whitelist unavailable.")
            return
        if not is_admin:
            await query.answer(text=_not_card_admin_text(caller_id), show_alert=True)
            return
        if not _channel_on(store, "telegram"):
            await query.answer(text="Telegram 目前沒有開放管理 LINE 授權（Web console 設定）")
            return
        if data == line_panel.OPEN_NEW:
            # From the decision card: post the panel as a NEW message so the card (often the only way to
            # approve a DM stranger) stays put.
            message = getattr(query, "message", None)
            thread_id = getattr(message, "message_thread_id", None)
            res = await self.send_line_panel(str(getattr(message, "chat_id", "")),
                                             {"thread_id": thread_id} if thread_id else None)
            await query.answer(text=None if res.success else "授權面板送出失敗")
            return
        try:
            with _acting(store, "telegram", str(caller_id)):
                view = line_panel.handle(store, data, actor=f"telegram:{caller_id}")
        except Exception as exc:
            logger.error("LINE panel action failed (data=%s): %s", data, exc)
            await query.answer(text="操作失敗")
            return
        await query.answer(text=view.toast or None)
        try:
            await query.edit_message_text(text=view.text, parse_mode=_base.ParseMode.HTML,
                                          reply_markup=self._panel_markup(view))
        except Exception as exc:  # "message is not modified" on a refresh with no change
            logger.debug("LINE panel edit skipped: %s", exc)

    async def _handle_line_whitelist_callback(self, query, data: str, cb: Dict[str, Any]) -> None:
        """``linewl:action:source_type:id`` — approve/ignore hit the shared store; skip is a no-op. Every
        store touch is guarded so a tap can never crash the Telegram receive path."""
        parts = data.split(":", 3)
        if len(parts) != 4:
            await query.answer(text="Invalid whitelist data.")
            return
        _, action, source_type, source_id = parts

        caller_id = str(getattr(query.from_user, "id", ""))
        # Base gate: the adapter's normal callback auth (same as every other button); then additionally
        # require whitelist-admin so only admins may mutate the whitelist.
        if not await self._callback_authorized(query, cb, "⛔ You are not authorized."):
            return

        try:
            store = _whitelist_store_class()()
        except Exception:
            store = None

        if store is not None:
            try:
                # Cross-platform admin: a LINE whitelist admin OR the Telegram recipient of the notify card
                # (whose Telegram id won't match the LINE admin list).
                checker = getattr(store, "is_card_admin", None)
                _is_admin = checker("telegram", caller_id) if checker else store.is_admin(caller_id)
                if not _is_admin:
                    await query.answer(text=_not_card_admin_text(caller_id), show_alert=True)
                    return
                if action in ("approve", "ignore") and not _channel_on(store, "telegram"):
                    await query.answer(text="Telegram 目前沒有開放管理 LINE 授權（Web console 設定）")
                    return
            except Exception:
                # Admin check unavailable — fail closed on mutations.
                if action in ("approve", "ignore"):
                    await query.answer(text="Whitelist unavailable.")
                    return

        user_display = getattr(query.from_user, "first_name", "User")
        outcome = None
        try:
            if action == "approve":
                if store is None:
                    await query.answer(text="Whitelist unavailable.")
                    return
                with _acting(store, "telegram", str(caller_id)):
                    res = store.approve_pending(source_id, added_by=caller_id)
                if isinstance(res, dict) and res.get("approved"):
                    scope = res.get("scope")
                    outcome = f"✅ Approved{f' ({scope})' if scope else ''} by {user_display}"
                else:
                    reason = res.get("reason") or "" if isinstance(res, dict) else ""
                    outcome = f"⚠️ Not approved{f': {reason}' if reason else ''}"
            elif action == "ignore":
                if store is None:
                    await query.answer(text="Whitelist unavailable.")
                    return
                with _acting(store, "telegram", str(caller_id)):
                    ok = store.ignore_pending(source_id)
                outcome = f"⛔ Ignored by {user_display}" if ok else "⚠️ Nothing to ignore"
            elif action == "skip":
                outcome = f"➖ Skipped by {user_display}"
            else:
                await query.answer(text="Unknown action.")
                return
        except Exception as exc:
            logger.error("Telegram whitelist decision failed (action=%s id=%s): %s", action, source_id, exc)
            await query.answer(text="Whitelist action failed.")
            return

        await query.answer(text=outcome or "Done")
        try:
            await query.edit_message_text(
                text=self.format_message(outcome or "Done"), parse_mode=_base.ParseMode.MARKDOWN_V2,
                reply_markup=None)
        except Exception:
            pass  # non-fatal if the edit fails


_live_adapter: "Optional[TelegramAdapter]" = None


def _telegram_adapter() -> "Optional[TelegramAdapter]":
    """The running gateway's Telegram adapter (falls back to the last one this plugin built)."""
    try:
        from gateway.config import Platform
        from gateway.run import _gateway_runner_ref

        runner = _gateway_runner_ref()
        adapter = runner.adapters.get(Platform("telegram")) if runner is not None else None
        if adapter is not None:
            return adapter
    except Exception:
        logger.debug("LINE panel: gateway runner lookup failed", exc_info=True)
    return _live_adapter


async def _line_command(raw_args: str = "", source=None) -> Optional[str]:
    """``/line`` — post the LINE authorization panel into this Telegram chat (whitelist admins only)."""
    if source is None:  # a core that does not hand plugin commands their chat
        return "這版 Hermes 核心沒有提供指令來源，/line 無法使用；請改用白名單通知卡上的「📋 授權面板」。"
    platform = getattr(source, "platform", None)
    platform = getattr(platform, "value", platform)
    if str(platform) != "telegram":
        return "請在 Telegram 使用 /line 開啟 LINE 授權面板。"
    try:
        store = _whitelist_store_class()()
        caller_id = str(getattr(source, "user_id", "") or "")
        if not store.is_card_admin("telegram", caller_id):
            return _not_card_admin_text(caller_id)
    except Exception:
        logger.warning("/line: whitelist store unavailable", exc_info=True)
        return "LINE 白名單外掛不可用。"
    adapter = _telegram_adapter()
    if adapter is None or getattr(type(adapter), "send_line_panel", None) is None:
        return "Telegram 介面尚未就緒，請稍後再試。"
    thread_id = getattr(source, "thread_id", None)
    res = await adapter.send_line_panel(str(source.chat_id), {"thread_id": thread_id} if thread_id else None)
    return None if getattr(res, "success", False) else f"授權面板送出失敗：{getattr(res, 'error', '')}"


def _build_adapter(config):
    """Mirror of upstream's factory (``TelegramAdapter`` + notification mode) for this subclass."""
    global _live_adapter
    adapter = TelegramAdapter(config)
    _live_adapter = adapter
    try:
        adapter._notifications_mode = _base._resolve_notifications_mode()
    except Exception:
        adapter._notifications_mode = "important"
    return adapter


class _OverrideContext:
    """Delegate every registration to the real ``PluginContext``; only ``register_platform`` is
    intercepted, to swap the adapter factory, so upstream's kwargs are reused verbatim."""

    def __init__(self, ctx, **overrides: Any) -> None:
        self._ctx = ctx
        self._overrides = overrides

    def register_platform(self, *args: Any, **kwargs: Any):
        kwargs.update(self._overrides)
        return self._ctx.register_platform(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ctx, name)


def register(ctx) -> None:
    """Plugin entry point: upstream's registration with this adapter."""
    _base.register(_OverrideContext(ctx, adapter_factory=_build_adapter))
    try:
        ctx.register_command("line", handler=_line_command, description="LINE 授權面板：群組、模式與成員")
    except Exception:
        logger.warning("could not register /line (LINE authorization panel)", exc_info=True)
