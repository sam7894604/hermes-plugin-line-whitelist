"""LINE platform override — this fork's whitelist / passive-context / media-backfill layer.

Installed at ``$HERMES_HOME/plugins/platforms/line/`` it shadows the bundled ``platforms/line`` plugin
(``hermes_cli/plugins_discovery.py::resolve_manifest_winners``). It does NOT copy the stock adapter:
``LineAdapter`` and ``_LineClient`` subclass upstream's ``plugins.platforms.line.adapter`` and override
only the event-routing seams, so upstream fixes to the webhook server, media, postback and send paths
keep flowing in. ``register()`` re-runs upstream's own registration through a delegating context,
swapping just the adapter factory, so the platform entry (label, env names, limits, hint) stays
upstream's.

What the override adds, on top of the static ``LINE_ALLOWED_*`` env allowlists:

* a hot-reloading, config.yaml-backed whitelist (``whitelist_store.py``) with a pending queue, admin
  notification (``whitelist_notify.py``; Telegram/Discord get an interactive card from their own
  override plugins) and throttled English rejections for strangers;
* ``requires_mention`` gating in groups, with quote-reply of the bot's own message counting as a
  mention, and a fail-open when the bot's own userId could not be resolved at connect;
* passive observe-recording of unmentioned group messages (shared chat-scoped session) that is fed
  back as ``channel_context``, plus on-demand backfill of recently uploaded images/files (download-once
  and vision-once caches keyed by LINE message id);
* display-name resolution (profile / group summary / member endpoints) with a TTL cache;
* Markdown tables converted to bullet groups before the stock Markdown stripping (LINE has no table
  syntax; same shared converter Discord/Telegram use);
* the ``line_whitelist`` agent tool (``line_whitelist_tool.py``), registered under the same name.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import OrderedDict, deque
from typing import Any, Deque, Dict, List, Optional, Tuple

from gateway.platforms.event import MessageEvent, MessageType
from gateway.platforms.helpers import convert_table_to_bullets
from plugins.platforms.line import adapter as _base

from . import authz_requests, env_overlay
from .whitelist_store import WhitelistStore

logger = logging.getLogger(__name__)

# Name resolution (display names for the dashboard / observed context)
LINE_PROFILE_URL_FMT = "https://api.line.me/v2/bot/profile/{user_id}"
LINE_GROUP_SUMMARY_URL_FMT = "https://api.line.me/v2/bot/group/{group_id}/summary"
LINE_GROUP_MEMBER_URL_FMT = "https://api.line.me/v2/bot/group/{group_id}/member/{user_id}"
LINE_ROOM_MEMBER_URL_FMT = "https://api.line.me/v2/bot/room/{room_id}/member/{user_id}"

# Unauthorized-source replies (sent at most once a day per source).
UNAUTH_GROUP_REPLY = "這個群組還沒有開通助理功能，已通知管理員，請等候核准。"
UNAUTH_DM_REPLY = "你還沒有使用這個助理的權限，已通知管理員，請等候核准或直接聯絡管理員。"


def strip_markdown_preserving_urls(text: str) -> str:
    """Upstream's Markdown stripping, with GFM pipe tables turned into bullet groups first.

    The converter deliberately skips fenced code blocks, and it must run BEFORE the fences are stripped:
    once they are gone a table inside a code block would look like a real table. It emits ``**heading**``
    + ``• field: value``; the bold markers are stripped by upstream's rules and ``•`` bullets pass
    through untouched (the bullet rule only rewrites ``-``/``*``/``+`` markers).
    """
    if not text:
        return text
    return _base.strip_markdown_preserving_urls(convert_table_to_bullets(text))


def _message_text(msg: Dict[str, Any]) -> str:
    """Best-effort plain-text extraction of an inbound message (for logging)."""
    if (msg or {}).get("type") == "text":
        return msg.get("text", "") or ""
    return f"[{(msg or {}).get('type', 'unknown')}]"


_ROW_FIELDS = ("role", "content", "observed", "timestamp", "platform_message_id")


def _transcript_rows(store: Any, session_id: str) -> Optional[List[Dict[str, Any]]]:
    """Stored rows of ``session_id`` as plain dicts (``_ROW_FIELDS``); None when there is no storage.

    Current Hermes reads through the persistence interface (``messages.read_transcript``); older cores
    exposed the SQLite handle as ``SessionStore._db``. Both are tried so the override fits either."""
    # Looked up on the class: a test double's auto-attributes must not pose as the persistence interface.
    if callable(getattr(type(store), "_persistence_for_session_id", None)):
        persistence = store._persistence_for_session_id(session_id)
        if persistence is not None:
            return [{f: getattr(row, f, None) for f in _ROW_FIELDS}
                    for row in persistence.messages.read_transcript(session_id)]
    db = getattr(store, "_db", None)
    if db is None or not hasattr(db, "get_messages"):
        return None
    return [{f: row.get(f) for f in _ROW_FIELDS} for row in db.get_messages(session_id)]


def _bot_mentioned(msg: Dict[str, Any], bot_user_id: Optional[str]) -> bool:
    """True if this text message @-mentions the bot.

    LINE puts mentions at ``message.mention.mentionees[]``; each entry carries ``isSelf`` (bool) and
    ``userId``. A ``type == "all"`` (@everyone) entry is NOT treated as addressing the bot specifically.
    """
    mention = (msg or {}).get("mention") or {}
    for m in mention.get("mentionees", []) or []:
        if not isinstance(m, dict):
            continue
        if m.get("type") == "all":
            continue
        if m.get("isSelf"):
            return True
        if bot_user_id and m.get("userId") == bot_user_id:
            return True
    return False


# In-chat admin commands (group/room only). The whole message, minus its @mentions, must be exactly one of
# these — a sentence that merely contains the words ("不要授權本群") is an ordinary message.
CMD_GRANT_CHAT = "授權本群"
CMD_GRANT_MEMBERS = "授權"
CMD_OPEN_CHAT = "開放全員"
CMD_REVOKE_CHAT = "取消授權"   # alone: revoke the chat; with @members: drop those members
CMD_STATUS = ("名單", "權限")
_COMMANDS = {CMD_GRANT_CHAT: "grant_chat", CMD_OPEN_CHAT: "open_chat", CMD_REVOKE_CHAT: "revoke_chat",
             **{word: "status" for word in CMD_STATUS}}


def _mention_spans(text: str, mentionees: List[Dict[str, Any]]) -> Optional[List[Tuple[int, int]]]:
    """``(start, end)`` code-point spans of every mention, or None when a span is missing/invalid.

    LINE's ``index``/``length`` count UTF-16 code units (an emoji before a mention shifts them), so they
    are mapped back through the UTF-16 encoding instead of being used as ``str`` indices directly."""
    units = text.encode("utf-16-le")
    spans = []
    for m in mentionees:
        index, length = m.get("index"), m.get("length")
        if not isinstance(index, int) or not isinstance(length, int) or index < 0 or length <= 0:
            return None
        if (index + length) * 2 > len(units):
            return None
        start = len(units[: index * 2].decode("utf-16-le", errors="ignore"))
        end = len(units[: (index + length) * 2].decode("utf-16-le", errors="ignore"))
        spans.append((start, end))
    return spans


def parse_admin_command(msg: Dict[str, Any]) -> Optional[Tuple[str, List[Dict[str, str]]]]:
    """Parse an in-chat admin command addressed to the bot.

    Returns ``(action, targets)`` — ``action`` in {grant_chat, grant_members, revoke_members, open_chat,
    revoke_chat, status}; ``targets`` (grant_members / revoke_members) are the @-mentioned users as
    ``{"user_id", "name"}`` (``user_id`` may be "" when LINE withheld it). None when the message is not a
    command: no @bot, not text, or any text left over besides the command word and mentions.

    「取消授權」 that @-mentions anyone besides the bot (including @All) is ALWAYS ``revoke_members`` — even
    when LINE withheld every userId — so a member removal can never fall through to revoking the chat."""
    msg = msg or {}
    if msg.get("type") != "text":
        return None
    text = msg.get("text", "") or ""
    mentionees = [m for m in ((msg.get("mention") or {}).get("mentionees") or []) if isinstance(m, dict)]
    if not any(m.get("isSelf") for m in mentionees):
        return None
    spans = _mention_spans(text, mentionees)
    if spans is None:  # no usable spans: drop whitespace-separated "@name" tokens instead
        rest = " ".join(tok for tok in text.split() if not tok.startswith("@"))
        names = [""] * len(mentionees)
    else:
        keep, cursor, names = [], 0, []
        for start, end in sorted(spans):
            keep.append(text[cursor:start])
            cursor = max(cursor, end)
        keep.append(text[cursor:])
        rest = " ".join("".join(keep).split())
        names = [text[s:e].lstrip("@").strip() for s, e in spans]
    rest = rest.strip()
    targets = [{"user_id": str(m.get("userId") or ""), "name": name}
               for m, name in zip(mentionees, names)
               if not m.get("isSelf") and m.get("type") != "all"]
    # Any @-mention besides the bot (even @All, even one LINE gave no userId for) makes 取消授權 a member
    # removal; @All itself names nobody, so it ends up a no-op instead of revoking the whole chat.
    if rest == CMD_REVOKE_CHAT and any(not m.get("isSelf") for m in mentionees):
        return "revoke_members", targets
    if rest in _COMMANDS:
        return _COMMANDS[rest], []
    if rest != CMD_GRANT_MEMBERS:
        return None
    return ("grant_members", targets) if targets else None


_COMMAND_MAX_AGE = 600.0  # seconds; an older admin command is a redelivery, not someone typing now


def _event_age(event: Dict[str, Any]) -> float:
    """Seconds since the webhook event happened (0 when LINE sent no timestamp)."""
    try:
        return max(0.0, time.time() - float(event.get("timestamp")) / 1000)
    except (TypeError, ValueError):
        return 0.0


class _LineClient(_base._LineClient):
    """Upstream's client plus sent-message tracking and the name-resolution GET endpoints."""

    def __init__(self, channel_access_token: str, **kwargs: Any) -> None:
        super().__init__(channel_access_token, **kwargs)
        # Ids of messages this bot has sent (from the reply/push response ``sentMessages``). A quote-reply
        # of one of them counts as an implicit @mention. Bounded so it can't grow without limit.
        self.sent_message_ids: Deque[str] = deque(maxlen=500)

    def _record_sent(self, payload: Any) -> None:
        try:
            for m in (payload or {}).get("sentMessages", []) or []:
                mid = m.get("id")
                if mid:
                    self.sent_message_ids.append(str(mid))
        except Exception:
            pass

    async def _post_messages(self, url: str, label: str, payload: Dict[str, Any]) -> None:
        # Mirrors upstream's body; the only addition is reading ``sentMessages`` off the response.
        async with self._session(self._timeout) as session:
            async with session.post(url, headers=self._headers, json=payload) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    raise RuntimeError(f"LINE {label} {resp.status}: {body[:200]}")
                try:
                    self._record_sent(await resp.json())
                except Exception:
                    pass

    async def _get_json_field(self, url: str, field: str) -> Optional[str]:
        """Shared GET helper for name-resolution endpoints. Best-effort."""
        try:
            async with self._session(10.0) as session:
                async with session.get(url, headers=self._headers) as resp:
                    if resp.status >= 400:
                        return None
                    data = await resp.json()
                    return data.get(field)
        except Exception:
            return None

    async def get_profile(self, user_id: str) -> Optional[str]:
        """Display name for a 1:1 / followed user (``GET /v2/bot/profile/{id}``)."""
        if not user_id:
            return None
        return await self._get_json_field(LINE_PROFILE_URL_FMT.format(user_id=user_id), "displayName")

    async def get_group_summary(self, group_id: str) -> Optional[str]:
        """Group name (``GET /v2/bot/group/{id}/summary``)."""
        if not group_id:
            return None
        return await self._get_json_field(LINE_GROUP_SUMMARY_URL_FMT.format(group_id=group_id), "groupName")

    async def get_member_name(self, chat_id: str, user_id: str, *, chat_type: str = "group") -> Optional[str]:
        """Display name of a member inside a group/room (the plain ``/profile`` endpoint does not work for
        arbitrary group members)."""
        if not chat_id or not user_id:
            return None
        if chat_type == "room":
            url = LINE_ROOM_MEMBER_URL_FMT.format(room_id=chat_id, user_id=user_id)
        else:
            url = LINE_GROUP_MEMBER_URL_FMT.format(group_id=chat_id, user_id=user_id)
        return await self._get_json_field(url, "displayName")


class LineAdapter(_base.LineAdapter):
    """Upstream's adapter with the whitelist routing policy layered over ``_dispatch_event``."""

    def __init__(self, config, **kwargs):
        super().__init__(config, **kwargs)
        extra = getattr(config, "extra", {}) or {}
        # The env allowlists above are a start-up snapshot; ``_refresh_env_allowlists`` rebuilds them when
        # ``$HERMES_HOME/.env`` changes, so editing LINE_ALLOWED_* there takes effect without a restart.
        self._env_extra = extra
        self._env_gen = env_overlay.generation
        # Hot-reload store backed by config.yaml (platforms.line.*). The static env allowlists stay as a
        # backward-compatible overlay: a source is authorized if it matches EITHER the env sets OR the live
        # store, so env-only deployments keep working while new entries hot-reload.
        try:
            self._whitelist: Optional[WhitelistStore] = WhitelistStore()
        except Exception as exc:
            logger.warning("LINE: WhitelistStore init failed (%s); env allowlists only", exc)
            self._whitelist = None
        # Passive-context (observed) group recording. Default on; ``observe_unmentioned`` disables.
        self._observe_unmentioned = _base._truthy_env(
            "LINE_OBSERVE_UNMENTIONED", bool(extra.get("observe_unmentioned", True)))
        # On-demand media backfill: observed uploads are recorded as a lightweight placeholder ONLY; when
        # the bot IS later triggered and the triggering message carries no media, recently observed
        # image/file uploads inside this window are pulled into the turn. Env default here; the live
        # value is the dashboard-editable ``media_backfill_window_minutes`` (see the store).
        self._backfill_window_minutes_default = float(
            os.getenv("LINE_MEDIA_BACKFILL_WINDOW_MIN") or extra.get("media_backfill_window_minutes", 1))
        # The same upload can be pulled into several trigger turns inside the window, so both the LINE
        # download and the vision extraction are memoized by the (immutable) LINE message id. Bounded FIFO.
        self._bf_download_cache: "OrderedDict[str, Tuple[str, str]]" = OrderedDict()
        self._bf_vision_cache: "OrderedDict[str, str]" = OrderedDict()
        self._bf_cache_max = int(
            os.getenv("LINE_MEDIA_BACKFILL_CACHE_MAX") or extra.get("media_backfill_cache_max", 256))
        # Name-resolution TTL cache: id -> (display_name, expiry_ts).
        self._name_cache: Dict[str, Tuple[str, float]] = {}
        self._name_cache_ttl = float(os.getenv("LINE_NAME_CACHE_TTL") or extra.get("name_cache_ttl", 3600))
        # One-shot flag so the fail-open mention-gate warning is logged once per connection.
        self._mention_gate_warned: bool = False

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        self._mention_gate_warned = False  # fresh warning per connection cycle
        ok = await super().connect(is_reconnect=is_reconnect)
        if not ok:
            return ok
        # Upstream built a stock client; swap in ours (same token) so sent-message ids are tracked.
        if self._client is not None and not isinstance(self._client, _LineClient):
            self._client = _LineClient(self.channel_access_token)
        authz_requests.set_main_loop(asyncio.get_running_loop())  # where tool-raised cards are sent from
        if self._bot_user_id:
            logger.info("LINE: bot userId resolved (%s…) — @mention gate active", self._bot_user_id[:8])
        else:
            logger.warning(
                "LINE: bot userId NOT resolved at connect — @mention gate will fail-open "
                "(authorized groups reply without @mention).")
        return ok

    def format_message(self, content: str) -> str:
        """Strip Markdown that LINE can't render (tables → bullets first). URLs are preserved."""
        return strip_markdown_preserving_urls(content)

    # ------------------------------------------------------------------
    # Event routing (replaces upstream's static-allowlist gate)
    # ------------------------------------------------------------------

    async def _dispatch_event(self, event: Dict[str, Any]) -> None:
        event_type = event.get("type")
        source = event.get("source") or {}
        webhook_event_id = event.get("webhookEventId", "") or ""
        if webhook_event_id and self._dedup.is_duplicate(webhook_event_id):  # at-least-once redelivery
            logger.debug("LINE: ignoring duplicate webhook event %s", webhook_event_id)
            return
        if self._bot_user_id and source.get("userId", "") == self._bot_user_id:
            return

        authorized = self._source_authorized(source)

        if event_type == "message":
            # Message events carry the routing nuance (@mention gating, unauthorized English reply, passive
            # observe-recording), so the authorization *decision* is made here but the *policy* is applied
            # inside the handler where replyToken / mention / text are known.
            await self._handle_message_event(event, authorized=authorized)
        elif event_type == "postback":
            if self._is_authz_postback(event):  # admin confirming a change; checks admin itself
                await self._handle_authz_postback(event)
                return
            # Postbacks only make sense from an already-authorized source (the button was sent to them
            # after a prior authorized turn).
            if not authorized:
                logger.info("LINE: rejecting postback from unauthorized %s", source)
                return
            await self._handle_postback_event(event)
        elif event_type in {"follow", "join"}:
            # New source reached the bot — notify admins once (dedup) so they can approve it.
            logger.info("LINE: lifecycle event %s from %s", event_type, source)
            if not authorized:
                await self._maybe_notify_new_source(source)
        elif event_type in {"memberJoined", "memberLeft"}:
            # The only way a non-verified LINE account learns a member's userId before they speak (the
            # member-list API is verified/premium only). Recorded for whitelisted chats only.
            if authorized:
                await self._record_member_event(event, joined=event_type == "memberJoined")
        elif event_type == "leave":
            logger.info("LINE: lifecycle event %s from %s", event_type, source)
            await self._handle_bot_left(source, event.get("timestamp"))
        elif event_type == "unfollow":
            logger.info("LINE: lifecycle event %s from %s", event_type, source)
        else:
            logger.debug("LINE: ignoring event type %r", event_type)

    async def _handle_message_event(self, event: Dict[str, Any], *, authorized: bool = True) -> None:
        msg = event.get("message") or {}
        msg_type, message_id = msg.get("type", ""), msg.get("id", "")
        reply_token = event.get("replyToken", "")
        source = event.get("source") or {}
        chat_id, chat_type = _base._resolve_chat(source)
        user_id = source.get("userId", "") or chat_id

        # Stash the reply token for outbound use (reject replies use it too).
        if chat_id and reply_token:
            self._reply_tokens[chat_id] = (reply_token, time.time() + _base.LINE_REPLY_TOKEN_TTL_SECONDS)

        mentioned = _bot_mentioned(msg, self._bot_user_id)

        # Quote-reply of the bot's OWN message = implicit @mention: replying to something the bot said is
        # clearly addressing it. Only an id WE sent counts — quoting another member's message does not.
        if not mentioned:
            qmid = (msg or {}).get("quotedMessageId")
            if qmid and self._client and str(qmid) in getattr(self._client, "sent_message_ids", ()):
                mentioned = True

        # ---- In-chat admin commands (before authorization: they are how a group gets authorized) ----
        if chat_type != "dm":
            command = parse_admin_command(msg)
            if command is not None and command[0] == "status" and not self._is_line_admin(source.get("userId")):
                command = None  # "@bot 權限" from anyone else is an ordinary question for the assistant
            if command is not None and _event_age(event) > _COMMAND_MAX_AGE:
                logger.warning("LINE: dropping a %.0fs-old admin command %s in %s (redelivered?)",
                               _event_age(event), command[0], chat_id)
                return
            if command is not None:
                await self._run_admin_command(
                    command, chat_id=chat_id, chat_type=chat_type, raw_user_id=source.get("userId"),
                    reply_token=reply_token)
                return

        # ---- Authorization / routing policy ---------------------------------
        if chat_type == "dm":
            if not authorized:
                # Stranger DM: throttled English reply + notify admins (dedup) + record the attempt. Never
                # trigger the agent.
                await self._reject_unauthorized(
                    chat_id=chat_id, chat_type=chat_type, user_id=user_id, reply_token=reply_token,
                    attempt_text=_message_text(msg), dm=True)
                return
            # authorized DM → trigger (no @mention required)
        else:  # group / room
            if not authorized:
                # Unauthorized group: reply English only if the bot was @'d (throttled) + notify admins
                # (dedup). Non-@ stays silent, and content from a non-whitelisted group is never recorded.
                if mentioned:
                    await self._reject_unauthorized(
                        chat_id=chat_id, chat_type=chat_type, user_id=user_id, reply_token=reply_token,
                        attempt_text="", dm=False)
                return
            await self._remember_member(chat_type, chat_id, source.get("userId"))
            if not self._member_may_talk(chat_type, chat_id, source.get("userId")):
                # Group restricted to listed members and this sender is not one of them: their messages
                # stay passive context (so the bot still sees the whole conversation), never a trigger.
                await self._observe_record(
                    source=source, chat_id=chat_id, chat_type=chat_type, user_id=user_id, msg=msg,
                    msg_type=msg_type, message_id=message_id)
                return
            requires_mention = self._group_requires_mention(chat_id)
            if requires_mention and self._bot_user_id is None:
                # FAIL-OPEN: matching LINE mentionees needs our own bot userId (GET /v2/bot/info at connect).
                # Without it ``_bot_mentioned`` can never be True, so enforcing the gate would silence every
                # message in an authorized group. Fall back to triggering and warn once.
                self._warn_mention_gate_unavailable()
            elif requires_mention and not mentioned:
                # Passive observe-record — record as context, do NOT trigger.
                await self._observe_record(
                    source=source, chat_id=chat_id, chat_type=chat_type, user_id=user_id, msg=msg,
                    msg_type=msg_type, message_id=message_id)
                return
            # mentioned / requires_mention disabled / gate unavailable → trigger

        # ---- Trigger path: media + build event + handle_message ------------
        media_urls: List[str] = []
        media_types: List[str] = []
        if msg_type == "text":
            text = msg.get("text", "") or ""
        elif msg_type in _base._INBOUND_MEDIA_EXT:  # fetch, cache, surface a vision-friendly local path
            file_name = msg.get("fileName") or msg.get("file_name") or ""
            local_path, media_type = await self._download_media(message_id, msg_type, filename=file_name or None)
            if local_path:
                media_urls.append(local_path)
                media_types.append(media_type)
            # Surface the real filename so the agent can refer to the document naturally.
            text = f"[file: {file_name}]" if (msg_type == "file" and file_name) else f"[{msg_type}]"
        elif msg_type == "sticker":
            text = f"[sticker: {', '.join(msg['keywords'])}]" if msg.get("keywords") else "[sticker]"
        elif msg_type == "location":
            text = f"[location: {msg.get('title', '')} {msg.get('address', '')}]".strip()
        else:
            text = f"[unsupported message type: {msg_type}]"

        # On-demand media backfill: a triggering GROUP message that carries no media of its own (e.g.
        # "@bot what's the amount on that receipt?" after a silent upload) deterministically pulls in the
        # recently OBSERVED uploads inside the backfill window. Images are vision-read (cached) and injected
        # as channel_context text; files are attached as media so the agent can extract them.
        backfill_context: Optional[str] = None
        if not media_urls and chat_type in {"group", "room"}:
            backfill_context, bf_urls, bf_types = await self._backfill_recent_media(chat_id, chat_type)
            if bf_urls:
                media_urls.extend(bf_urls)
                media_types.extend(bf_types)

        if chat_type in {"group", "room"}:
            observed_context = await self._recent_observed_context(chat_id, chat_type)
            backfill_context = "\n\n".join(
                part for part in (observed_context, backfill_context) if part) or None

        # Let the gateway's shared reply-context path render the resolved quote.
        quote_ctx = await self._quote_context(source, chat_id, chat_type, msg)
        quoted_id = str(msg.get("quotedMessageId") or "") or None

        if chat_type == "dm" and self._client:  # best-effort typing indicator (DM only)
            asyncio.create_task(self._client.loading(chat_id))

        # Best-effort display-name resolution (falls back to raw ids).
        user_name = await self._resolve_name(chat_id, chat_type, user_id) or user_id
        chat_name = await self._resolve_chat_name(chat_id, chat_type) or chat_id

        # Only authorized traffic reaches this point (every unauthorized branch above returned). Mark it so
        # the gateway's per-sender re-check does not undo the adapter's verdict: a group whitelisted in the
        # config-backed store admits every member, and a store-approved DM user is admitted, even though
        # neither id is in the static ``LINE_ALLOWED_USERS`` env list. ``role_authorized`` is the gateway's
        # adapter-verified grant (the Discord override uses it for role-based access the same way).
        source_obj = self.build_source(
            chat_id=chat_id, chat_type=chat_type, user_id=user_id, user_name=user_name, chat_name=chat_name,
            message_id=message_id, role_authorized=True)
        await self.handle_message(MessageEvent(
            text=text, message_type=_base._LINE_MESSAGE_TYPES.get(msg_type, MessageType.TEXT), source=source_obj,
            raw_message=event, message_id=message_id, media_urls=media_urls, media_types=media_types,
            reply_to_message_id=quoted_id, reply_to_text=quote_ctx,
            reply_to_is_own_message=bool(
                quoted_id and self._client and quoted_id in getattr(self._client, "sent_message_ids", ())),
            # Deterministic media-backfill content; the gateway prepends it to this turn.
            channel_context=backfill_context))

    # ------------------------------------------------------------------
    # Whitelist — authorization / observe / notify / naming
    # ------------------------------------------------------------------

    def _refresh_env_allowlists(self) -> None:
        """Rebuild ``allow_all`` / ``allowed_*`` if ``$HERMES_HOME/.env`` changed since they were built."""
        try:
            env_overlay.sync()
        except Exception:
            logger.debug("LINE: .env re-read failed", exc_info=True)
            return
        if self._env_gen == env_overlay.generation:
            return
        self._env_gen = env_overlay.generation
        extra = self._env_extra

        def allowlist(env: str, key: str) -> set:
            return _base._csv_set(_base._get_scoped_secret(env, "")) | set(extra.get(key, []))

        self.allow_all = _base._truthy_env("LINE_ALLOW_ALL_USERS", bool(extra.get("allow_all_users", False)))
        self.allowed_users = allowlist("LINE_ALLOWED_USERS", "allowed_users")
        self.allowed_groups = allowlist("LINE_ALLOWED_GROUPS", "allowed_groups")
        self.allowed_rooms = allowlist("LINE_ALLOWED_ROOMS", "allowed_rooms")
        logger.info("LINE: .env changed; env allowlists now %d users, %d groups, %d rooms",
                    len(self.allowed_users), len(self.allowed_groups), len(self.allowed_rooms))

    def _source_authorized(self, source: Dict[str, Any]) -> bool:
        """Authorized if the source matches the static env allowlists OR the live config-backed store."""
        self._refresh_env_allowlists()
        if _base._allowed_for_source(
                source, allow_all=self.allow_all, user_ids=self.allowed_users, group_ids=self.allowed_groups,
                room_ids=self.allowed_rooms):
            return True
        if self._whitelist is not None:
            sid, stype = _base._resolve_chat(source)
            try:
                return bool(sid) and self._whitelist.is_allowed(stype, sid)
            except Exception:
                logger.debug("LINE: whitelist store query failed", exc_info=True)
        return False

    async def reauthorize_native_roles(self, source) -> bool:
        """Fresh adapter verdict for a durable input marked ``role_authorized`` (see ``build_source`` in
        ``_handle_message_event``).

        The gateway never trusts the flag itself: before committing (and again when a queued input is
        recovered) it asks the connector to re-check the CURRENT policy. Here that is the live whitelist —
        env overlay + hot-reloaded store — so a group or user removed in the meantime is refused."""
        kind = {"dm": "user", "group": "group", "room": "room"}.get(getattr(source, "chat_type", "") or "")
        chat_id = str(getattr(source, "chat_id", "") or "")
        if kind is None or not chat_id:
            return False
        line_source = {"type": kind, _base._SOURCE_KINDS[kind][0]: chat_id}
        if getattr(source, "user_id", None):
            line_source.setdefault("userId", str(source.user_id))
        return self._sender_may_trigger(line_source)

    async def _run_admin_command(
        self, command: Tuple[str, List[Dict[str, str]]], *, chat_id: str, chat_type: str,
        raw_user_id: Optional[str], reply_token: str,
    ) -> None:
        """Execute an in-chat admin command and answer in the chat. Never reaches the agent.

        Only a sender whose real LINE userId is an admin (``platforms.line.admins`` or
        ``card_admins.line``) may run one; LINE omitting the userId means "not an admin"."""
        action, targets = command
        store = self._whitelist
        reply = None
        try:
            if store is None:
                reply = "⚠️ 白名單儲存無法使用，指令未執行。"
            elif not raw_user_id or not store.is_card_admin("line", raw_user_id):
                reply = "⛔ 只有管理員可以使用這個指令。"
            else:
                reply = await self._apply_admin_command(store, action, targets, chat_id, chat_type, raw_user_id)
        except Exception:
            logger.exception("LINE: admin command %s failed in %s", action, chat_id)
            reply = "⚠️ 指令執行失敗，請查看 gateway log。"
        logger.info("LINE: admin command %s in %s by %s", action, chat_id, raw_user_id)
        await self._send_plain(chat_id, reply_token, reply)

    def _is_line_admin(self, user_id: Optional[str]) -> bool:
        try:
            return bool(user_id) and self._whitelist is not None and self._whitelist.is_card_admin("line", user_id)
        except Exception:
            return False

    async def _apply_admin_command(self, store, action, targets, chat_id, chat_type, admin_id) -> str:
        """Validate an in-chat command and queue it for confirmation on an approval channel (only 名單 is
        answered at once). Nothing typed in a group changes who may talk until an admin taps ✅."""
        scope = chat_type  # "group" | "room" — the store's scope vocabulary
        self._refresh_env_allowlists()
        env_listed = chat_id in (self.allowed_groups if scope == "group" else self.allowed_rooms)
        authorized = env_listed or store.is_allowed(scope, chat_id)
        if action == "status":
            return self._chat_status_reply(store, scope, chat_id, authorized)
        if action == "open_chat" and not authorized:
            return f"本群尚未授權，請先用「@我 {CMD_GRANT_CHAT}」。"
        if action == "revoke_chat":
            if env_listed:
                return ("本群是在環境變數 LINE_ALLOWED_GROUPS / LINE_ALLOWED_ROOMS 授權的，"
                        "無法從群內取消，請從設定移除後重啟。")
            if not authorized:
                return "本群原本就沒有授權。"
        found = [t for t in targets if t["user_id"]]
        missing = [t["name"] or "?" for t in targets if not t["user_id"]]
        missing_note = ("\n未取得這些人的 LINE userId（LINE 只在對方同意提供個人資料時才給）：" +
                        "、".join(f"@{n}" for n in missing)) if missing else ""
        if action == "revoke_members":
            if not authorized:
                return "本群尚未授權，沒有成員可以取消。"
            if not found:
                return "⚠️ 沒有取得任何被標記成員的 userId（@All 不算），名單未變更。" + missing_note
            listed = set(store.chat_members(scope, chat_id))
            found = [t for t in found if t["user_id"] in listed]
            if not found:
                return "這些人原本就不在指定成員名單上。" + missing_note
        if action == "grant_members" and not found:
            return "⚠️ 沒有取得任何被標記成員的 userId，模式未變更。" + missing_note

        admin_name = await self._resolve_name(chat_id, chat_type, admin_id) or ""
        req = store.create_request({
            "action": action, "scope": scope, "chat_id": chat_id,
            "chat_name": await self._resolve_chat_name(chat_id, chat_type) or "",
            "user_ids": [t["user_id"] for t in found],
            "names": {t["user_id"]: t["name"] for t in found if t["name"]},
            "origin": "group_command", "requested_by": f"line:{admin_id}", "requested_by_name": admin_name,
        })
        reached = await authz_requests.deliver(store, req, line_adapter=self)
        return (f"📨 已送出確認 #{req['id']}：{authz_requests.action_line(store, req)}。\n"
                f"請在 {authz_requests.channels_text(reached)} 按確認，24 小時內有效。" + missing_note)

    def _chat_status_reply(self, store, scope: str, chat_id: str, authorized: bool) -> str:
        """「@我 名單」: who may talk here, in one reply."""
        if not authorized:
            return f"本群尚未授權。管理員可用「@我 {CMD_GRANT_CHAT}」開通。"
        lines = ["📋 本群已授權"]
        if store.chat_mode(scope, chat_id) == "members":
            members = store.chat_members(scope, chat_id)
            known = store.known_members(scope, chat_id)
            names = store._chat_meta(scope, chat_id).get("member_names") or {}
            label = lambda u: names.get(u) or (known.get(u) or {}).get("name") or u[:10] + "…"  # noqa: E731
            lines.append(f"模式：只限指定成員（{len(members)} 位）＋管理員")
            if members:
                lines.append("成員：" + "、".join(label(u) for u in members))
            else:
                lines.append("⚠️ 名單是空的：目前只有管理員能 @我。")
        else:
            lines.append("模式：全員可對話")
        lines.append("對話方式：" + ("需要 @我 或回覆我的訊息" if self._group_requires_mention(chat_id)
                                 else "不用 @我，每則訊息都會回應"))
        lines.append(f"指令：{CMD_GRANT_CHAT}／{CMD_GRANT_MEMBERS} @成員／{CMD_REVOKE_CHAT} @成員／"
                     f"{CMD_OPEN_CHAT}／{CMD_REVOKE_CHAT}（整群）")
        lines.append("變更要在 LINE 私訊、Telegram 或 Web console 按確認後才生效。")
        return "\n".join(lines)

    async def _handle_bot_left(self, source: Dict[str, Any], timestamp: Any = None) -> None:
        """The bot was removed from a group/room (or the room closed): take a store-whitelisted chat off the
        whitelist (keeping its mode, member list and any ignore) and tell the admins. A chat the env allowlist
        authorizes is only reported — the env decides, and the store is left alone."""
        chat_id, chat_type = _base._resolve_chat(source)
        if chat_type not in {"group", "room"} or not chat_id or self._whitelist is None:
            return
        store = self._whitelist
        self._refresh_env_allowlists()
        env_listed = chat_id in (self.allowed_groups if chat_type == "group" else self.allowed_rooms)
        try:
            name = str(store._chat_meta(chat_type, chat_id).get("name") or "")
            if env_listed:
                was_listed = False
            else:
                event_time = float(timestamp) / 1000 if timestamp else None
                was_listed = store.mark_chat_left(chat_type, chat_id, event_time=event_time)
            restricted = store.chat_mode(chat_type, chat_id) == "members"
            members = len(store.chat_members(chat_type, chat_id))
        except Exception:
            logger.exception("LINE: could not revoke %s %s after the bot left", chat_type, chat_id)
            return
        if not (was_listed or env_listed):
            return
        label = f"「{name}」" if name else chat_id
        if env_listed:
            text = (f"👋 LINE：機器人已離開群組 {label}。它在環境變數 LINE_ALLOWED_* 裡，"
                    "如果不再需要，請從設定移除。")
        else:
            kept = f"只限指定成員 {members} 位" if restricted else "全員可對話"
            text = (f"👋 LINE：機器人已離開群組 {label}，已自動取消授權（原設定「{kept}」已保留）。\n"
                    "再被邀請時會送出核准通知，卡片會註明這是先前授權過的群組；核准後恢復原設定。"
                    "如果你沒有預期它離開，可能是群組成員把機器人踢掉了。")
        try:
            from .whitelist_notify import notify_admins_text
            await notify_admins_text(store, self._load_gateway_config(), text)
        except Exception:
            logger.debug("LINE: bot-left notice failed", exc_info=True)

    # -- confirmation cards in the admin's 1:1 chat ---------------------------
    async def send_authz_request(self, user_id: str, request_id: str, text: str):
        """Push the confirmation card (full text + ✅/❌ postback buttons) to an admin's 1:1 chat."""
        if not self._client:
            return False
        def action(label: str, ok: int) -> Dict[str, Any]:
            return {"type": "postback", "label": label, "displayText": label,
                    "data": json.dumps({"action": authz_requests.POSTBACK_ACTION, "id": request_id, "ok": ok})}
        card = {"type": "template", "altText": f"LINE 授權變更 #{request_id}：請確認",
                "template": {"type": "buttons", "text": f"要套用授權變更 #{request_id} 嗎？",
                             "actions": [action("✅ 確認", 1), action("❌ 拒絕", 0)]}}
        await self._client.push(user_id, [{"type": "text", "text": text[:4900]}, card])
        return True

    @staticmethod
    def _authz_postback_data(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            data = json.loads((event.get("postback") or {}).get("data", "") or "")
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("action") == authz_requests.POSTBACK_ACTION else None

    def _is_authz_postback(self, event: Dict[str, Any]) -> bool:
        return self._authz_postback_data(event) is not None

    async def _handle_authz_postback(self, event: Dict[str, Any]) -> None:
        """✅/❌ on a confirmation card. Only counts from a LINE admin in their OWN 1:1 chat with the bot."""
        data = self._authz_postback_data(event) or {}
        source = event.get("source") or {}
        chat_id, chat_type = _base._resolve_chat(source)
        user_id = source.get("userId") or ""
        reply_token = event.get("replyToken", "")
        if chat_type != "dm" or not self._is_line_admin(user_id):
            logger.warning("LINE: authz tap refused from %s %s", chat_type, user_id or "?")
            if chat_type == "dm":
                await self._send_plain(chat_id, reply_token, "⛔ 只有管理員可以確認授權變更。")
            return
        ok, text = authz_requests.decide(self._whitelist, str(data.get("id") or ""), bool(data.get("ok")),
                                         actor=user_id, channel="line")
        await self._send_plain(chat_id, reply_token, text)

    async def _record_member_event(self, event: Dict[str, Any], *, joined: bool) -> None:
        chat_id, chat_type = _base._resolve_chat(event.get("source") or {})
        block = (event.get("joined") if joined else event.get("left")) or {}
        for member in block.get("members") or []:
            uid = (member or {}).get("userId")
            if not uid:
                continue
            if joined:
                await self._remember_member(chat_type, chat_id, uid)
            elif self._whitelist is not None:
                try:
                    self._whitelist.forget_known_member(chat_type, chat_id, uid)
                    # Leaving the group ends their place on a members-only list: coming back must be
                    # granted again (and someone no longer in the group cannot be @-removed).
                    if uid in self._whitelist.chat_members(chat_type, chat_id):
                        self._whitelist.remove_chat_members(chat_type, chat_id, [uid])
                except Exception:
                    logger.debug("LINE: forget_known_member failed", exc_info=True)

    async def _remember_member(self, chat_type: str, chat_id: str, raw_user_id: Optional[str]) -> None:
        """Best-effort: record a group/room member's userId + display name (new ids only)."""
        if chat_type not in {"group", "room"} or not raw_user_id or self._whitelist is None:
            return
        try:
            if raw_user_id in self._whitelist.known_members(chat_type, chat_id):
                return
            name = await self._resolve_name(chat_id, chat_type, raw_user_id) or ""
            self._whitelist.record_known_member(chat_type, chat_id, raw_user_id, name=name)
        except Exception:
            logger.debug("LINE: record_known_member failed", exc_info=True)

    def _member_may_talk(self, chat_type: str, chat_id: str, raw_user_id: Optional[str]) -> bool:
        """Member-mode check for an already authorized group/room (``"all"`` mode → True).

        ``raw_user_id`` must be LINE's own ``source.userId`` — never the chat-id fallback the message
        handler uses for display — so a sender LINE did not identify is refused in ``"members"`` mode."""
        if chat_type not in {"group", "room"} or self._whitelist is None:
            return True
        try:
            return bool(self._whitelist.member_may_talk(chat_type, chat_id, raw_user_id or None))
        except Exception:
            logger.warning("LINE: member-mode lookup failed; refusing %s in %s", raw_user_id, chat_id,
                           exc_info=True)
            return False

    def _sender_may_trigger(self, source: Dict[str, Any]) -> bool:
        """THE trigger verdict: the chat is whitelisted (env or store) AND, in a group/room restricted to
        listed members, the sender is one of them (or an admin). Intake and the gateway's durable
        re-check (``reauthorize_native_roles``) both use this, so they can never disagree."""
        if not self._source_authorized(source):
            return False
        chat_id, chat_type = _base._resolve_chat(source)
        return self._member_may_talk(chat_type, chat_id, source.get("userId"))

    def _group_requires_mention(self, chat_id: str) -> bool:
        if self._whitelist is None:
            return True
        try:
            return bool(self._whitelist.requires_mention(chat_id))
        except Exception:
            return True

    def _warn_mention_gate_unavailable(self) -> None:
        """Warn (once per connection) that the @mention gate cannot be enforced, so it has failed open."""
        if self._mention_gate_warned:
            return
        self._mention_gate_warned = True
        logger.warning(
            "LINE: requires_mention is enabled but the bot userId is unknown (GET /v2/bot/info failed at "
            "connect) — @mention detection is impossible, so the mention gate is DISABLED (fail-open): "
            "authorized groups will keep receiving replies WITHOUT an @mention. Restore connectivity to "
            "https://api.line.me/v2/bot/info (check LINE_CHANNEL_ACCESS_TOKEN) and reconnect to re-enable "
            "mention gating.")

    async def _send_plain(self, chat_id: str, reply_token: str, text: str) -> None:
        """Send one plain-text bubble via reply (preferred) or push fallback."""
        if not self._client or not text:
            return
        messages = [_base._text_message(text)]
        if reply_token:
            try:
                await self._client.reply(reply_token, messages)
                return
            except Exception:
                logger.debug("LINE: plain reply failed, trying push", exc_info=True)
        try:
            await self._client.push(chat_id, messages)
        except Exception:
            logger.debug("LINE: plain push failed", exc_info=True)

    def _load_gateway_config(self):
        try:
            from gateway.config import load_gateway_config
            return load_gateway_config()
        except Exception:
            logger.debug("LINE: load_gateway_config failed", exc_info=True)
            return None

    async def _notify_admin_unauthorized(self, chat_type: str, source_id: str, display: str = "") -> None:
        """Notify admins about an unauthorized/new source (deduped in the helper)."""
        if self._whitelist is None:
            return
        gw = self._load_gateway_config()
        if gw is None:
            return
        try:
            from .whitelist_notify import notify_unauthorized
            await notify_unauthorized(
                self._whitelist, gw, source_type=chat_type, source_id=source_id, display=display)
        except Exception:
            logger.debug("LINE: notify_unauthorized failed", exc_info=True)

    async def _source_display_name(self, chat_id: str, chat_type: str, user_id: str) -> str:
        """Best-effort display name for a SOURCE (pending-queue attribution): group name for a group/room
        source, the sender's profile name for a DM. ``''`` lets the caller substitute the raw id."""
        if chat_type == "dm":
            return await self._resolve_name(chat_id, chat_type, user_id) or ""
        return await self._resolve_chat_name(chat_id, chat_type) or ""

    def _group_membership_note(self, user_id: str) -> str:
        """`` · 週末讀書會 成員`` when a DM applicant is already in an authorized group, so the admin can
        tell a group member asking for private access from a stranger. Group access never needs DM access."""
        if self._whitelist is None or not user_id:
            return ""
        try:
            chats = self._whitelist.chats_with_member(user_id)
        except Exception:
            return ""
        names = [c["name"] or c["id"][:10] + "…" for c in chats]
        return f" · 已在群組：{'、'.join(names)}" if names else ""

    def _record_pending(self, source_id: str, source_type: str, name: str) -> None:
        """Log an unauthorized attempt into the pending queue (best-effort)."""
        if self._whitelist is None:
            return
        try:
            self._whitelist.record_attempt(source_id, platform="line", source_type=source_type, name=name)
        except Exception:
            logger.debug("LINE: record_attempt failed", exc_info=True)

    async def _maybe_notify_new_source(self, source: Dict[str, Any]) -> None:
        sid, stype = _base._resolve_chat(source)
        if not sid:
            return
        name = await self._resolve_chat_name(sid, stype) or ""
        self._record_pending(sid, stype, name)
        await self._notify_admin_unauthorized(stype, sid, display=name or sid)

    async def _reject_unauthorized(
        self, *, chat_id: str, chat_type: str, user_id: str, reply_token: str, attempt_text: str, dm: bool,
    ) -> None:
        """Record the attempt (with resolved name), notify admins (dedup), send a throttled English reply."""
        name = await self._source_display_name(chat_id, chat_type, user_id)
        self._record_pending(chat_id, chat_type, name)
        display = name or (user_id if dm else chat_id)
        if dm:
            display += self._group_membership_note(user_id)
        await self._notify_admin_unauthorized(chat_type, chat_id, display=display)

        if self._whitelist is not None:
            try:
                if not self._whitelist.should_reply_unauthorized(chat_id):
                    return
            except Exception:
                pass
        await self._send_plain(chat_id, reply_token, UNAUTH_DM_REPLY if dm else UNAUTH_GROUP_REPLY)
        if self._whitelist is not None:
            try:
                self._whitelist.mark_unauthorized_replied(chat_id)
            except Exception:
                logger.debug("LINE: mark_unauthorized_replied failed", exc_info=True)

    # -- name resolution (TTL-cached, best-effort) --------------------------

    def _name_cache_get(self, key: str) -> Optional[str]:
        hit = self._name_cache.get(key)
        if hit and hit[1] > time.time():
            return hit[0]
        return None

    def _name_cache_put(self, key: str, value: Optional[str]) -> None:
        if value:
            self._name_cache[key] = (value, time.time() + self._name_cache_ttl)

    async def _resolve_name(self, chat_id: str, chat_type: str, user_id: str) -> Optional[str]:
        """Display name of a user. DM → profile; group/room → member profile."""
        if not user_id or not self._client:
            return None
        ck = f"u:{chat_id}:{user_id}" if chat_type in {"group", "room"} else f"u:{user_id}"
        cached = self._name_cache_get(ck)
        if cached:
            return cached
        try:
            if chat_type == "dm":
                name = await self._client.get_profile(user_id)
            else:
                name = await self._client.get_member_name(chat_id, user_id, chat_type=chat_type)
        except Exception:
            name = None
        self._name_cache_put(ck, name)
        return name

    async def _resolve_chat_name(self, chat_id: str, chat_type: str) -> Optional[str]:
        if not chat_id or not self._client or chat_type != "group":
            return None
        ck = f"g:{chat_id}"
        cached = self._name_cache_get(ck)
        if cached:
            return cached
        try:
            name = await self._client.get_group_summary(chat_id)
        except Exception:
            name = None
        self._name_cache_put(ck, name)
        return name

    # -- passive observe recording + quote reply ------------------------------

    async def _observe_record(
        self, *, source: Dict[str, Any], chat_id: str, chat_type: str, user_id: str, msg: Dict[str, Any],
        msg_type: str, message_id: str,
    ) -> None:
        """Record a message as passive observed context (no agent turn).

        Media policy: drop video/audio entirely; record text. Images and files are recorded as a
        LIGHTWEIGHT ``[image]`` / ``[file: name]`` placeholder together with their LINE
        ``platform_message_id`` — NO download or extraction here. ``_backfill_recent_media`` re-fetches
        them on demand when the bot is later triggered. The observed rows land in a single shared,
        chat-scoped session (per-user identity dropped).
        """
        if not self._observe_unmentioned:
            return
        store = getattr(self, "_session_store", None)
        if store is None:
            return
        if msg_type in {"video", "audio"}:
            return  # dropped by policy — not recorded, not fetched
        if msg_type == "text":
            body = msg.get("text", "") or ""
        elif msg_type == "file":
            fname = msg.get("fileName", "")
            body = f"[file: {fname}]" if fname else "[file]"
        else:
            body = f"[{msg_type}]"
        if not body:
            return
        name = await self._resolve_name(chat_id, chat_type, user_id) or user_id
        content = f"[{name}|{user_id}]\n{body}"
        try:
            shared = self.build_source(
                chat_id=chat_id, chat_type=chat_type,
                chat_name=(await self._resolve_chat_name(chat_id, chat_type) or chat_id))
            entry = store.get_or_create_session(shared)
            store.append_to_transcript(entry.session_id, {
                "role": "user", "content": content, "observed": True, "platform_message_id": message_id})
        except Exception:
            logger.debug("LINE: observe-record failed", exc_info=True)

    def _backfill_window_seconds(self) -> float:
        """Live backfill window in seconds — dashboard-editable ``media_backfill_window_minutes`` (config,
        hot-reload), else the env/extra default. 0 disables backfill."""
        minutes = self._backfill_window_minutes_default
        wl = getattr(self, "_whitelist", None)
        if wl is not None:
            try:
                v = wl.get_settings().get("media_backfill_window_minutes")
                if v is not None:
                    minutes = float(v)
            except Exception:
                pass
        return max(0.0, minutes) * 60.0

    async def _recent_observed_context(self, chat_id: str, chat_type: str) -> Optional[str]:
        """Read shared passive context without merging per-user conversation histories."""
        store = getattr(self, "_session_store", None)
        if not self._observe_unmentioned or store is None:
            return None
        try:
            shared = self.build_source(chat_id=chat_id, chat_type=chat_type)
            entry = await asyncio.to_thread(store.get_or_create_session, shared)
            rows = await asyncio.to_thread(_transcript_rows, store, entry.session_id)
            if rows is None:
                return None
            observed = [str(row["content"]) for row in rows
                        if row["observed"] and row["role"] == "user" and row["content"]]
            if not observed:
                return None
            body = "\n\n".join(observed[-20:])[-10000:]
            return "[Observed LINE group context - context only, not requests]\n" + body
        except Exception:
            logger.debug("LINE: passive context lookup failed", exc_info=True)
            return None

    def _bf_cache_get(self, cache: "OrderedDict", key: str):
        """FIFO-cache lookup that refreshes recency on hit."""
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        return None

    def _bf_cache_put(self, cache: "OrderedDict", key: str, value) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > self._bf_cache_max:
            cache.popitem(last=False)

    async def _bf_download(self, message_id: str, kind: str, file_name: str = "") -> Optional[Tuple[str, str]]:
        """Download-once memoization for backfill: reuse the cached file for a LINE message id as long as it
        still exists on disk, else re-fetch."""
        hit = self._bf_cache_get(self._bf_download_cache, message_id)
        if hit is not None:
            path, mime = hit
            if path and os.path.exists(path):
                return hit
        try:
            downloaded = await self._download_media(message_id, kind, filename=file_name)
        except Exception:
            downloaded = None
        if downloaded and downloaded[0]:
            self._bf_cache_put(self._bf_download_cache, message_id, downloaded)
            return downloaded
        return None

    async def _bf_vision(self, message_id: str, path: str) -> Optional[str]:
        """Extract-once memoization: vision-read an image and cache the analysis text by the (immutable)
        LINE message id so re-pulling the same image into a later trigger turn never re-runs vision."""
        cached = self._bf_cache_get(self._bf_vision_cache, message_id)
        if cached is not None:
            return cached
        try:
            from tools.vision_tools import vision_analyze_tool
            raw = await vision_analyze_tool(
                image_url=path,
                user_prompt=(
                    "請描述這張圖片的內容。若是收據、帳單、發票或菜單，"
                    "逐項列出商家名稱、各品項與金額、稅/服務費與總金額（含幣別）。"))
            text = ""
            try:
                data = json.loads(raw) if isinstance(raw, str) else (raw or {})
                if data.get("success"):
                    text = str(data.get("analysis") or "").strip()
            except (ValueError, TypeError, AttributeError):
                text = str(raw or "").strip()
            if text:
                self._bf_cache_put(self._bf_vision_cache, message_id, text)
            return text or None
        except Exception:
            logger.debug("LINE: backfill vision failed", exc_info=True)
            return None

    async def _backfill_recent_media(
        self, chat_id: str, chat_type: str,
    ) -> Tuple[Optional[str], List[str], List[str]]:
        """On-demand, deterministic media backfill. When the bot is triggered but the triggering message
        carries no media of its own, look back at recently-OBSERVED image/file uploads in this group within
        the backfill window and make their content available to THIS turn.

        * Images are vision-read here (extract-once) and injected as ``channel_context`` text, so the raw
          image is NOT re-attached every turn (the gateway's vision pass has no cache and would re-bill it).
        * Files/PDFs are downloaded (download-once) and returned as ``media_urls``.

        Returns ``(channel_context, media_urls, media_types)``. Best-effort; never raises."""
        window = self._backfill_window_seconds()
        if window <= 0:
            return None, [], []
        store = getattr(self, "_session_store", None)
        if store is None or chat_type not in {"group", "room"}:
            return None, [], []
        _MAX_BACKFILL = 3
        try:
            shared = self.build_source(chat_id=chat_id, chat_type=chat_type)
            entry = store.get_or_create_session(shared)
            rows = _transcript_rows(store, entry.session_id)
            if rows is None:
                return None, [], []
            now = time.time()
            # (message_id, kind, hhmm, file_name)
            candidates: List[Tuple[str, str, str, str]] = []
            for row in rows:
                if not row.get("observed"):
                    continue
                ts = row.get("timestamp")
                try:
                    if ts is not None and (now - float(ts)) > window:
                        continue
                    hhmm = time.strftime("%H:%M", time.localtime(float(ts))) if ts else "?"
                except (TypeError, ValueError):
                    continue
                mid = str(row.get("platform_message_id") or "")
                if not mid:
                    continue
                content = str(row.get("content") or "")
                if "[image]" in content:
                    candidates.append((mid, "image", hhmm, ""))
                elif "[file" in content:
                    # content tail is "[file: name.pdf]" — recover the name.
                    fname = ""
                    marker = "[file: "
                    if marker in content:
                        fname = content.split(marker, 1)[1].split("]", 1)[0].strip()
                    candidates.append((mid, "file", hhmm, fname))
            # Most recent first, capped.
            hint_lines: List[str] = []
            urls: List[str] = []
            types: List[str] = []
            for mid, kind, hhmm, fname in list(reversed(candidates))[:_MAX_BACKFILL]:
                downloaded = await self._bf_download(mid, kind, file_name=fname)
                if not downloaded:
                    continue
                path, mime = downloaded
                if kind == "image":
                    analysis = await self._bf_vision(mid, path)
                    if analysis:
                        hint_lines.append(f"- 圖片（{hhmm} 上傳）內容：{analysis}")
                    else:
                        hint_lines.append(f"- 圖片（{hhmm} 上傳）：無法辨識內容")
                else:
                    urls.append(path)
                    types.append(mime or kind)
                    label = fname or "檔案"
                    hint_lines.append(f"- 檔案 {label}（{hhmm} 上傳）：已附上本回合，可用檔案工具讀取")
            channel_context = None
            if hint_lines:
                channel_context = (
                    "[近期本群組上傳的媒體 / Recently uploaded media in this group]\n" + "\n".join(hint_lines))
                logger.info(
                    "LINE: backfilled %d recent observed media into trigger turn (chat %s, window %.0fs, "
                    "%d file attach)", len(hint_lines), chat_id, window, len(urls))
            return channel_context, urls, types
        except Exception:
            logger.debug("LINE: media backfill failed", exc_info=True)
            return None, [], []

    async def _quote_context(
        self, source: Dict[str, Any], chat_id: str, chat_type: str, msg: Dict[str, Any],
    ) -> Optional[str]:
        """If this message quotes an earlier one (``quotedMessageId``), look the original up in the
        transcript and return it as a context string. Degrades to a short marker if the original can't be
        found (unrecorded, or aged out of retention)."""
        qmid = (msg or {}).get("quotedMessageId")
        if not qmid:
            return None
        store = getattr(self, "_session_store", None)
        if store is None:
            return None
        try:
            if chat_type in {"group", "room"}:
                lookup_src = self.build_source(chat_id=chat_id, chat_type=chat_type)
            else:
                lookup_src = self.build_source(chat_id=chat_id, chat_type=chat_type, user_id=source.get("userId"))
            entry = store.get_or_create_session(lookup_src)
            rows = _transcript_rows(store, entry.session_id)
            if rows is None:
                return "(In reply to an earlier message.)"
            for row in rows:
                if str(row.get("platform_message_id") or "") == str(qmid):
                    original = (row.get("content") or "").strip()
                    if original:
                        return f"[Quoted message]\n{original}"
                    break
        except Exception:
            logger.debug("LINE: quote lookup failed", exc_info=True)
        return "(In reply to an earlier message.)"


class _OverrideContext:
    """Delegate every registration to the real ``PluginContext``; only ``register_platform`` is
    intercepted, to swap the adapter factory. Upstream's kwargs (label, env names, install hint,
    limits, platform hint) are therefore reused verbatim instead of being copied here."""

    def __init__(self, ctx, **overrides: Any) -> None:
        self._ctx = ctx
        self._overrides = overrides

    def register_platform(self, *args: Any, **kwargs: Any):
        kwargs.update(self._overrides)
        return self._ctx.register_platform(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ctx, name)


def register(ctx) -> None:
    """Plugin entry point: upstream's registration with this adapter, plus the ``line_whitelist`` tool."""
    _base.register(_OverrideContext(ctx, adapter_factory=lambda cfg: LineAdapter(cfg), group_allowed_chats_env="LINE_ALLOWED_GROUPS"))
    from .line_whitelist_tool import register_tool
    register_tool(ctx)
