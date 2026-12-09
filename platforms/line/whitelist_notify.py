"""LINE whitelist — unauthorized-source notification + dedup helper (Phase 1).

The adapter calls :func:`notify_unauthorized` when a message arrives from a
source that is not on the whitelist. This helper owns the "notify admins at
most once per source" policy (delegated to
:meth:`WhitelistStore.should_notify_unauthorized`) and the actual delivery via
the shared ``_send_to_platform`` sender.

It is intentionally **defensive**: any failure (missing config, sender import
error, network) is swallowed and logged — an unauthorized-source event must
never crash the adapter's receive path. It returns ``True`` only when a
notification was actually dispatched.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from .whitelist_store import WhitelistStore

logger = logging.getLogger(__name__)

__all__ = ["notify_unauthorized", "notify_admins_text"]


def _resolve_notify_target(store: WhitelistStore, config: Any) -> "tuple[Optional[str], bool]":
    """Resolve where admin notices go, as ``(target, explicit)``.

    Priority: ``platforms.line.unauthorized_notify`` (explicit override, ``explicit=True``) →
    ``config.get_home_channel("line").chat_id`` (``explicit=False``) → ``(None, False)``.

    The home channel is often a group, so callers send it a notice WITHOUT names or ids
    (see :data:`HOME_NOTICE`); only an explicit admin target gets the details.
    """
    # explicit override on the line config
    try:
        line_cfg = store._line_config()  # internal, but same-package helper
        override = line_cfg.get("unauthorized_notify")
        if override:
            return str(override), True
    except Exception:
        pass

    # home channel
    try:
        from gateway.config import Platform

        home = config.get_home_channel(Platform("line"))
        if home is not None and getattr(home, "chat_id", None):
            return str(home.chat_id), False
    except Exception:
        logger.debug("notify_unauthorized: home-channel resolution failed", exc_info=True)
    return None, False


# What the home channel gets instead of the detailed notice: no group names, user names or ids.
HOME_NOTICE = "🔔 LINE 授權有新的待處理項目，請管理員到 Web console 查看。"


# Platform prefixes an ``unauthorized_notify`` / home-channel target may carry,
# e.g. ``"telegram:123456789"`` means "send via Telegram to chat 123456789".
_KNOWN_TARGET_PLATFORMS = {
    "line", "telegram", "discord", "slack", "mattermost", "webhook",
    "yuanbao", "weixin", "teams",
}


def _parse_target(target: str) -> "tuple[str, str]":
    """Split a delivery target into ``(platform_name, chat_id)``.

    ``"telegram:123456789"`` → ``("telegram", "123456789")``. A bare id with no
    known-platform prefix defaults to the LINE platform (home-channel case).
    """
    if ":" in target:
        head, rest = target.split(":", 1)
        if head in _KNOWN_TARGET_PLATFORMS and rest:
            return head, rest
    return "line", target


def _platform_sender():
    """The gateway's shared ``_send_to_platform`` coroutine.

    It lives in ``gateway.outbound.send`` since upstream f8acc26834 (2026-11-16); older cores keep it in
    ``tools.send_message_tool``."""
    try:
        from gateway.outbound.send import _send_to_platform
    except ImportError:
        from tools.send_message_tool import _send_to_platform
    return _send_to_platform


def _resolve_pconfig(config: Any, platform: Any) -> Any:
    """Best-effort fetch of a PlatformConfig object for the sender."""
    try:
        platforms = getattr(config, "platforms", None)
        if isinstance(platforms, dict):
            return platforms.get(platform)
    except Exception:
        logger.debug("notify_unauthorized: pconfig resolution failed", exc_info=True)
    return None


async def _send_text(config: Any, target: str, text: str) -> None:
    from gateway.config import Platform

    plat_name, chat_id = _parse_target(target)
    platform = Platform(plat_name)
    await _platform_sender()(platform, _resolve_pconfig(config, platform), chat_id, text)


async def notify_admins_text(store: WhitelistStore, config: Any, text: str) -> bool:
    """Send a plain informational notice (no buttons, no dedup) to the admin notify target. When only the
    LINE home channel is configured, it gets :data:`HOME_NOTICE` instead of ``text``.

    Returns ``True`` iff it was sent. Never raises."""
    try:
        target, explicit = _resolve_notify_target(store, config)
        if not target:
            logger.warning("notify_admins_text: no notify target; dropping %r", text[:80])
            return False
        await _send_text(config, target, text if explicit else HOME_NOTICE)
        return True
    except Exception:
        logger.exception("notify_admins_text failed")
        return False


async def notify_unauthorized(
    store: WhitelistStore,
    config: Any,
    *,
    source_type: str,
    source_id: str,
    display: str = "",
) -> bool:
    """Notify admins about an unauthorized/new LINE source, at most once.

    Returns ``True`` iff a notification was actually sent. Never raises.
    """
    try:
        if not store.should_notify_unauthorized(source_id):
            return False

        who = display or source_id
        if source_type in ("group", "room"):
            # Is this the group the admin authorized before (re-invited after a kick) or a brand-new one
            # that merely shares its name? The id never changes, so say which — and what approval restores.
            try:
                from .authz_requests import chat_state_line

                who = f"{who}\n{chat_state_line(store, source_type, source_id)}"
            except Exception:
                logger.debug("notify_unauthorized: chat state line failed", exc_info=True)
        kind = {"dm": "私訊", "group": "群組", "room": "聊天室"}.get(source_type, source_type)
        message = (
            f"🔔 LINE：未授權的{kind}想使用助理\n"
            f"名稱：{who}\n"
            f"ID：{source_id}\n"
            "可在 Telegram /line、Dashboard 或 line_whitelist 工具核准或忽略。"
        )

        # Interactive decision cards go out through the same cross-platform delivery as authorization
        # requests: every platform ticked in approval_channels whose adapter has ``send_whitelist_decision``
        # (Telegram, Discord), to that platform's card admins / notify target (never a home channel).
        try:
            from .authz_requests import broadcast

            reached = await broadcast(store, "send_whitelist_decision", config=config,
                                      source_type=source_type, source_id=source_id, name=who)
        except Exception:
            logger.debug("notify_unauthorized: card delivery failed, falling back to text", exc_info=True)
            reached = []
        if reached:
            store.mark_unauthorized_notified(source_id)
            return True

        # No card went out anywhere: plain text to the notify target.
        target, explicit = _resolve_notify_target(store, config)
        if not target:
            logger.warning(
                "notify_unauthorized: no card target or notify target for %s %s; skipping",
                source_type,
                source_id,
            )
            return False
        await _send_text(config, target, message if explicit else HOME_NOTICE)
        store.mark_unauthorized_notified(source_id)
        return True
    except Exception:
        logger.exception(
            "notify_unauthorized failed for %s %s", source_type, source_id
        )
        return False
