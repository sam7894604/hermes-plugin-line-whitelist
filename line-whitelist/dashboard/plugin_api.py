"""LINE whitelist dashboard plugin — backend API routes.

Mounted at ``/api/plugins/line-whitelist/`` by the dashboard plugin system
(see ``hermes_cli/web_server._mount_plugin_api_routes``).

This layer is intentionally thin, mirroring ``plugins/kanban/dashboard/
plugin_api.py``: every handler is a small wrapper around either the Phase-1
``WhitelistStore`` (allowlist CRUD), the shared ``hermes_state.SessionDB``
data layer (communication records — the same store the core ``/api/sessions``
endpoints read), or a direct call to the LINE Messaging API (name resolution).

Auth
----
Like the kanban plugin and the core ``/api/webhooks`` handlers, these routes
carry **no per-route FastAPI ``Depends(...)`` auth**. They inherit the
dashboard's process-wide auth gate (``hermes_cli.web_server`` middleware),
which requires the session bearer token / cookie on every ``/api/plugins/...``
request. There is nothing extra to wire up here.

Records reuse
-------------
``GET /records`` does NOT re-implement session storage. It opens the same
``hermes_state.SessionDB`` the core session endpoints use and filters rows to
those whose ``session_key`` begins with ``line:`` — no HTTP self-loop.

Name resolution
---------------
``GET /resolve`` runs inside the web_server process (NOT the LINE adapter), so
it reads the channel access token from env / config itself and calls the LINE
profile/group-summary endpoints directly, with a small TTL cache. On any
failure it falls back to echoing the raw id so the UI always has *something*
to show.
"""

from __future__ import annotations

import functools
import importlib.util
from pathlib import Path
import logging
import os
import sys
import time
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

log = logging.getLogger(__name__)

router = APIRouter()

# Valid allowlist scopes. Kept in sync with the WhitelistStore contract
# (users / groups / rooms). ``add``/``remove`` accept the singular scope names
# the store uses; ``list`` returns the plural buckets.
VALID_SCOPES = ("user", "group", "room")

# The dashboard/URL scope vocabulary is user/group/room; the WhitelistStore's
# scope vocabulary is dm/group/room. Translate at this boundary so adding or
# removing a *user* doesn't hit "unknown scope: 'user'" (store.add/remove/list
# only understand "dm"). group/room pass through unchanged.
_UI_TO_STORE_SCOPE = {"user": "dm", "group": "group", "room": "room"}


def _store_scope(ui_scope: Optional[str]) -> Optional[str]:
    if ui_scope is None:
        return None
    return _UI_TO_STORE_SCOPE.get(ui_scope, ui_scope)


# ---------------------------------------------------------------------------
# WhitelistStore access
# ---------------------------------------------------------------------------
#
# The store ships with the LINE platform override plugin (fork-plugins/platforms/line), not with
# this dashboard plugin. Resolve it lazily per request so this module still mounts when the LINE
# plugin is not installed — the endpoints then return a clean 503 instead of the whole router
# failing to import.


def _whitelist_store_module():
    """The LINE override plugin's ``whitelist_store``: the module the plugin manager already loaded
    (gateway process, any profile scope), else a path import from the installed plugin dir (the
    dashboard process never loads platform plugins)."""
    for name, mod in list(sys.modules.items()):
        if name.startswith("hermes_plugins.platforms__line") and name.endswith(".whitelist_store") and mod is not None:
            return mod
    cached = sys.modules.get("hermes_fork_line_whitelist_store")
    if cached is not None:
        return cached
    from hermes_constants import get_hermes_home
    path = get_hermes_home() / "plugins" / "platforms" / "line" / "whitelist_store.py"
    spec = importlib.util.spec_from_file_location("hermes_fork_line_whitelist_store", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"LINE whitelist store not installed at {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.modules["hermes_fork_line_whitelist_store"] = mod
    return mod


def _authz_module():
    """The LINE plugin's ``authz_requests`` (sibling of the store): the loaded package module in the gateway
    process, else a path import (it imports nothing from the plugin, so it loads on its own)."""
    store_mod = _whitelist_store_module()
    name = getattr(store_mod, "__name__", "")
    if name.endswith(".whitelist_store"):
        pkg_mod = sys.modules.get(name[: -len(".whitelist_store")] + ".authz_requests")
        if pkg_mod is not None:
            return pkg_mod
    cached = sys.modules.get("hermes_fork_line_authz_requests")
    if cached is not None:
        return cached
    path = Path(getattr(store_mod, "__file__", "")).with_name("authz_requests.py")
    spec = importlib.util.spec_from_file_location("hermes_fork_line_authz_requests", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"LINE authz requests not installed at {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.modules["hermes_fork_line_authz_requests"] = mod
    return mod


def _sync_env() -> None:
    """Re-read LINE_ALLOWED_* / LINE_ALLOW_ALL_USERS from ``$HERMES_HOME/.env`` if it changed, so the console
    shows an edit on the next refresh instead of after a dashboard restart (``env_overlay`` beside the store)."""
    try:
        mod = sys.modules.get("hermes_fork_line_env_overlay")
        if mod is None:
            store_mod = _whitelist_store_module()
            name = getattr(store_mod, "__name__", "")
            if name.endswith(".whitelist_store"):
                mod = sys.modules.get(name[: -len(".whitelist_store")] + ".env_overlay")
        if mod is None:
            path = Path(getattr(_whitelist_store_module(), "__file__", "")).with_name("env_overlay.py")
            spec = importlib.util.spec_from_file_location("hermes_fork_line_env_overlay", path)
            if spec is None or spec.loader is None:
                return
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            sys.modules["hermes_fork_line_env_overlay"] = mod
        mod.sync()
    except Exception:
        log.debug("line-whitelist: .env re-read failed", exc_info=True)


def _get_store():
    """Return a :class:`WhitelistStore` instance, or raise 503 when the LINE plugin is absent or the config
    is unreadable (the store would answer with empty lists, which the console must not show as real)."""
    try:
        WhitelistStore = _whitelist_store_module().WhitelistStore
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=(
                "LINE whitelist store unavailable "
                f"(platforms/line override plugin not installed: {exc})"
            ),
        )
    store = WhitelistStore()
    problem = getattr(store, "config_problem", None)
    detail = problem() if callable(problem) else ""
    if detail:
        raise HTTPException(status_code=503, detail=detail)
    return store


def _as_web(fn):
    """Run an endpoint as the web console: the store's audit log records its changes under ``web``."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            ctx = _whitelist_store_module()._AUDIT_CTX
        except Exception:
            ctx = None
        token = ctx.set({"channel": "web", "actor": "dashboard", "quiet": False}) if ctx is not None else None
        try:
            return fn(*args, **kwargs)
        finally:
            if token is not None:
                ctx.reset(token)

    return wrapper


def _whitelist_error_cls():
    """Return the ``WhitelistError`` type if the LINE plugin is installed, else ``None`` (so ``remove``
    can map the store's admin-no-delete guard to a 4xx without a hard import dependency)."""
    try:
        return _whitelist_store_module().WhitelistError
    except Exception:
        return None


# ---------------------------------------------------------------------------
# GET /whitelist  — list users / groups / rooms
# ---------------------------------------------------------------------------

@router.get("/whitelist")
def list_whitelist(
    scope: Optional[str] = Query(
        None, description="Restrict to a single scope: user|group|room",
    ),
):
    """Return the current allowlist grouped by scope.

    Shape: ``{"users": [...], "groups": [...], "rooms": [...]}`` where each
    entry is whatever the store records (typically ``{id, note, added_by,
    added_at}``). When ``scope`` is passed, only that bucket is populated.
    """
    if scope is not None and scope not in VALID_SCOPES:
        raise HTTPException(
            status_code=400,
            detail=f"scope must be one of {VALID_SCOPES}",
        )
    store = _get_store()
    try:
        data = store.list(scope=_store_scope(scope))
    except Exception as exc:
        log.warning("whitelist list failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"list failed: {exc}")
    # Normalise to the documented buckets so the UI can rely on the shape even
    # if the store omits an empty bucket.
    return {
        "users": data.get("users", []),
        "groups": data.get("groups", []),
        "rooms": data.get("rooms", []),
    }


# ---------------------------------------------------------------------------
# GET /authorized  — merged authorized picture (store ∪ env overlay)
# ---------------------------------------------------------------------------
#
# The LINE gate authorizes a source if it is in the store whitelist OR in the
# env overlay (LINE_ALLOWED_USERS / _GROUPS / _ROOMS, comma-separated). The
# plain ``GET /whitelist`` only surfaces the store half, so env-authorized ids
# are invisible there. This endpoint merges both and annotates each entry with
# ``source`` (store|env), ``admin`` (users only), and ``locked`` (admin OR env
# — neither is deletable from the dashboard).

# scope -> (store list bucket, store meta bucket, env var name)
_AUTHORIZED_SCOPES = (
    ("users", "LINE_ALLOWED_USERS"),
    ("groups", "LINE_ALLOWED_GROUPS"),
    ("rooms", "LINE_ALLOWED_ROOMS"),
)


def _parse_env_ids(var_name: str) -> list[str]:
    """Parse a comma-separated env overlay var into a list of ids.

    Blank entries and surrounding whitespace are dropped; order is preserved
    and duplicates are de-duped (first occurrence wins).
    """
    _sync_env()
    raw = os.getenv(var_name, "") or ""
    out: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        ident = part.strip()
        if ident and ident not in seen:
            seen.add(ident)
            out.append(ident)
    return out


def _store_entry_fields(bucket_meta: dict, raw_entry: Any) -> dict:
    """Normalise one store list entry (+ its meta) to the /authorized shape.

    Handles both store flavours:
      * real store — the list holds bare id strings, names/notes live in the
        separate ``meta[bucket]`` map keyed by id;
      * a store whose list already holds ``{id, name, note, added_by,
        added_at}`` dicts (meta folded in).
    Meta (when present) fills any field the entry itself omits.
    """
    if isinstance(raw_entry, dict):
        ident = str(raw_entry.get("id", ""))
        entry = dict(raw_entry)
    else:
        ident = str(raw_entry)
        entry = {"id": ident}
    meta = bucket_meta.get(ident) if isinstance(bucket_meta, dict) else None
    if isinstance(meta, dict):
        for k in ("name", "note", "added_by", "added_at"):
            if entry.get(k) in (None, "") and meta.get(k) not in (None, ""):
                entry[k] = meta.get(k)
    return {
        "id": ident,
        "name": entry.get("name") or "",
        "note": entry.get("note") or "",
        "added_by": entry.get("added_by") or "",
        "added_at": entry.get("added_at"),
    }


@router.get("/authorized")
def list_authorized():
    """Return the merged authorized picture per scope (store ∪ env overlay).

    Shape::

        {"users":  [{id, name, added_by, added_at, note,
                     source: "store"|"env", admin: bool, locked: bool,
                     also_in_env?: bool}, ...],
         "groups": [...],
         "rooms":  [...]}

    * STORE entries carry ``source:"store"`` and their meta (name/note/…). If
      the same id is *also* present in the env overlay it is flagged
      ``also_in_env:true`` (store is the managed copy, so ``source`` stays
      "store").
    * ENV-only entries carry ``source:"env"`` and ``locked:true`` — they are
      managed via env, not removable from the dashboard.
    * ``admin`` is ``store.is_admin(id)`` for the *users* scope (best-effort;
      a store without that method degrades to ``False``).
    * ``locked`` is ``True`` when ``admin`` OR ``source=="env"``; the UI hides
      the delete button for locked rows.
    * ``added_at`` is passed through raw (epoch seconds); the UI formats it.
    """
    store = _get_store()
    is_admin = getattr(store, "is_admin", None)

    try:
        data = store.list()
    except Exception as exc:
        log.warning("authorized list failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"authorized list failed: {exc}")

    meta = data.get("meta") if isinstance(data, dict) else None
    meta = meta if isinstance(meta, dict) else {}

    out: dict[str, list] = {}
    for bucket, env_var in _AUTHORIZED_SCOPES:
        bucket_meta = meta.get(bucket) if isinstance(meta.get(bucket), dict) else {}
        env_ids = _parse_env_ids(env_var)
        env_set = set(env_ids)

        rows: list[dict] = []
        store_ids: set[str] = set()
        for raw_entry in (data.get(bucket) or []):
            fields = _store_entry_fields(bucket_meta, raw_entry)
            ident = fields["id"]
            if not ident:
                continue
            store_ids.add(ident)
            admin = False
            if bucket == "users" and callable(is_admin):
                try:
                    admin = bool(is_admin(ident))
                except Exception:
                    admin = False
            row = dict(fields)
            row["source"] = "store"
            row["admin"] = admin
            row["locked"] = admin  # env doesn't lock a store-managed id
            if ident in env_set:
                row["also_in_env"] = True
            rows.append(row)

        # env-only ids (present in the overlay but not the store)
        for ident in env_ids:
            if ident in store_ids:
                continue
            admin = False
            if bucket == "users" and callable(is_admin):
                try:
                    admin = bool(is_admin(ident))
                except Exception:
                    admin = False
            rows.append({
                "id": ident,
                "name": "",
                "note": "",
                "added_by": "env",
                "added_at": None,
                "source": "env",
                "admin": admin,
                "locked": True,  # env-managed → not deletable from dashboard
            })

        member_scope = _BUCKET_TO_MEMBER_SCOPE.get(bucket)
        if member_scope and callable(getattr(store, "chat_mode", None)):
            for row in rows:
                try:
                    row["mode"] = store.chat_mode(member_scope, row["id"])
                    row["member_count"] = len(store.chat_members(member_scope, row["id"]))
                    if callable(getattr(store, "mention_override", None)):
                        row["requires_mention"] = store.mention_override(member_scope, row["id"])
                except Exception:
                    log.debug("member mode lookup failed for %s", row["id"], exc_info=True)
        out[bucket] = rows
    return out


# ---------------------------------------------------------------------------
# Members-only mode for groups / rooms
# ---------------------------------------------------------------------------
#
# A whitelisted group admits every member ("all") unless it is switched to "members": then only the
# listed userIds (plus admins) may trigger the agent. ``known`` lists the members the adapter has seen
# join or speak, so the operator can pick people who never wrote to the bot.

_BUCKET_TO_MEMBER_SCOPE = {"groups": "group", "rooms": "room"}
_MEMBER_SCOPES = ("group", "room")


def _member_scope(scope: str) -> str:
    if scope not in _MEMBER_SCOPES:
        raise HTTPException(status_code=400, detail=f"scope must be one of {_MEMBER_SCOPES}")
    return scope


def _members_view(store, scope: str, chat_id: str) -> dict:
    meta = store._chat_meta(scope, chat_id) if hasattr(store, "_chat_meta") else {}
    names = meta.get("member_names") if isinstance(meta.get("member_names"), dict) else {}
    known = store.known_members(scope, chat_id)
    members = store.chat_members(scope, chat_id)
    member_set = set(members)
    return {
        "scope": scope,
        "id": chat_id,
        "mode": store.chat_mode(scope, chat_id),
        "members": [{"id": m, "name": names.get(m) or (known.get(m) or {}).get("name", "")} for m in members],
        "known": sorted(
            ({"id": uid, "name": (row or {}).get("name", ""), "seen_at": (row or {}).get("seen_at"),
              "is_member": uid in member_set} for uid, row in known.items()),
            key=lambda r: r.get("seen_at") or 0, reverse=True),
    }


@router.get("/members/{scope}/{id}")
def get_members(scope: str, id: str):
    """``{scope, id, mode, members: [{id, name}], known: [{id, name, seen_at, is_member}]}``."""
    return _members_view(_get_store(), _member_scope(scope), id)


class MembersBody(BaseModel):
    user_ids: list[str]


@router.post("/members/{scope}/{id}")
@_as_web
def add_members(scope: str, id: str, payload: MembersBody):
    """Add userIds and switch the chat to members-only mode (idempotent)."""
    scope = _member_scope(scope)
    ids = [u.strip() for u in (payload.user_ids or []) if u and u.strip()]
    if not ids:
        raise HTTPException(status_code=400, detail="user_ids is required")
    bad = [u for u in ids if not u.startswith("U")]
    if bad:
        raise HTTPException(status_code=400, detail=f"LINE user ids start with 'U': {bad}")
    store = _get_store()
    store.add_chat_members(scope, id, ids, added_by="dashboard")
    return {"ok": True, **_members_view(store, scope, id)}


@router.delete("/members/{scope}/{id}/{user_id}")
@_as_web
def remove_member(scope: str, id: str, user_id: str):
    """Drop one member (idempotent). The mode is unchanged: an emptied members-only chat admits admins only."""
    scope = _member_scope(scope)
    store = _get_store()
    store.remove_chat_members(scope, id, [user_id])
    return {"ok": True, **_members_view(store, scope, id)}


class ModeBody(BaseModel):
    mode: str


@router.post("/members/{scope}/{id}/mode")
@_as_web
def set_mode(scope: str, id: str, payload: ModeBody):
    """``all`` → every member may talk (list kept); ``members`` → only listed members + admins."""
    scope = _member_scope(scope)
    store = _get_store()
    if payload.mode == "all":
        store.open_chat(scope, id)
    elif payload.mode == "members":
        store.add_chat_members(scope, id, [], added_by="dashboard")
    else:
        raise HTTPException(status_code=400, detail="mode must be 'all' or 'members'")
    return {"ok": True, **_members_view(store, scope, id)}


# ---------------------------------------------------------------------------
# POST /whitelist  — add {scope, id, note?}
# ---------------------------------------------------------------------------

class AddWhitelistBody(BaseModel):
    scope: str
    id: str
    note: Optional[str] = None


@router.post("/whitelist")
@_as_web
def add_whitelist(payload: AddWhitelistBody):
    """Add an id to the allowlist under ``scope``.

    Returns ``{"ok": True, "entry": {...}}`` on success. Rejects unknown
    scopes and blank ids with a 400.
    """
    if payload.scope not in VALID_SCOPES:
        raise HTTPException(
            status_code=400,
            detail=f"scope must be one of {VALID_SCOPES}",
        )
    entry_id = (payload.id or "").strip()
    if not entry_id:
        raise HTTPException(status_code=400, detail="id is required")

    store = _get_store()
    WhitelistError = _whitelist_error_cls()
    try:
        entry = store.add(
            _store_scope(payload.scope),
            entry_id,
            added_by="dashboard",
            note=payload.note,
        )
    except Exception as exc:
        # Surface store-level validation (e.g. malformed id / duplicate) as 4xx.
        if WhitelistError is not None and isinstance(exc, WhitelistError):
            raise HTTPException(status_code=400, detail=str(exc))
        log.warning("whitelist add failed: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "entry": entry}


# ---------------------------------------------------------------------------
# DELETE /whitelist/{scope}/{id}  — remove
# ---------------------------------------------------------------------------

@router.delete("/whitelist/{scope}/{id}")
@_as_web
def remove_whitelist(scope: str, id: str):
    """Remove an id from the allowlist.

    DELETE is **idempotent**: whether the id was present (removed now) or
    already absent (no-op), the desired end state — "id is not in the
    whitelist" — holds, so we return 200. The response carries ``removed`` /
    ``already_absent`` so the UI can tell the two apart. The store enforces the
    "admin entry cannot be deleted" rule and raises ``WhitelistError``, which we
    surface as a 409 so the UI can show why the delete was refused.

    (Previously this returned 404 when ``store.remove`` was falsy — but the
    store returns ``None``/``False`` for a *successful* no-present-op removal,
    so a genuine delete was mis-reported to the UI as 404 while the config was
    in fact written. The store now returns a proper bool and this handler treats
    the operation as idempotent.)
    """
    if scope not in VALID_SCOPES:
        raise HTTPException(
            status_code=400,
            detail=f"scope must be one of {VALID_SCOPES}",
        )
    store = _get_store()
    WhitelistError = _whitelist_error_cls()
    try:
        removed = bool(store.remove(_store_scope(scope), id))
    except Exception as exc:
        if WhitelistError is not None and isinstance(exc, WhitelistError):
            # Admin-protected / policy refusal → 409 Conflict.
            raise HTTPException(status_code=409, detail=str(exc))
        log.warning("whitelist remove failed: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc))

    # Env-overlay ids live in LINE_ALLOWED_{USERS,GROUPS,ROOMS}, not the store,
    # so ``store.remove`` reports ``already_absent`` for them and deleting does
    # nothing. When the id is *only* in the env overlay, say so cleanly (still a
    # 200 — the store state the dashboard owns is unchanged and correct) with an
    # ``env_managed`` hint so the UI can explain it must be edited via env.
    env_var = {
        "user": "LINE_ALLOWED_USERS",
        "group": "LINE_ALLOWED_GROUPS",
        "room": "LINE_ALLOWED_ROOMS",
    }.get(scope)
    env_managed = (
        not removed
        and env_var is not None
        and id in _parse_env_ids(env_var)
    )
    return {
        "ok": True,
        "scope": scope,
        "id": id,
        "removed": removed,
        "already_absent": not removed,
        "env_managed": env_managed,
    }


# ---------------------------------------------------------------------------
# Pending queue — attempts awaiting an operator's approve / ignore decision
# ---------------------------------------------------------------------------
#
# Mirrors the whitelist handlers: same lazy store import, same auth, same
# WhitelistError → 4xx mapping. The Phase-A store exposes:
#
#     store.list_pending() -> list[dict]
#     store.approve_pending(id, added_by="") -> dict
#     store.ignore_pending(id) -> bool
#
# Approve is **idempotent**: an already-approved / unknown id is a clean 200
# (NOT a 404) — the desired end state ("this attempt is resolved") holds either
# way. This deliberately mirrors the DELETE /whitelist idempotency fix; don't
# reintroduce a 404-on-success. A genuine policy refusal (WhitelistError, e.g.
# admin-only / malformed) is a 409.


@router.get("/pending")
def list_pending():
    """Return the pending-attempt queue awaiting an approve/ignore decision.

    Shape: ``{"pending": [ {platform, source_type, id, name, first_seen,
    last_seen, count, last_notified, last_replied, status}, ... ]}`` — whatever
    the store records per attempt. The list is passed through verbatim.
    """
    store = _get_store()
    try:
        pending = store.list_pending()
    except Exception as exc:
        log.warning("pending list failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"pending list failed: {exc}")
    rows = list(pending or [])
    try:  # where each chat stands now (authorized before? left? restricted?) — same line the cards show
        authz = _authz_module()
        for row in rows:
            scope = row.get("source_type")
            if scope in ("dm", "group", "room"):
                row["state"] = authz.chat_state_line(store, scope, row.get("id", ""))
    except Exception as exc:
        log.debug("pending state lines unavailable: %s", exc)
    for row in rows:
        try:
            row.update(_pending_context(store, row))
        except Exception:
            log.debug("pending context failed for %s", row.get("id"), exc_info=True)
    return {"pending": rows}


def _pending_context(store, row: dict) -> dict:
    """Structured "have we seen this before?" facts for a pending card.

    Groups/rooms: ``previous`` = ``None`` for a never-authorized chat, else ``{left_at, removed, mode,
    member_count, requires_mention}`` — what approving restores. DMs: ``in_groups`` = the authorized chats
    this person is already in (group access never opens DMs)."""
    scope, chat_id = row.get("source_type"), row.get("id", "")
    if scope in _MEMBER_SCOPES and hasattr(store, "_chat_meta"):
        meta = store._chat_meta(scope, chat_id)
        if not (meta.get("left_at") or meta.get("added_at")):
            return {"previous": None}
        return {"previous": {
            "left_at": meta.get("left_at"),
            "removed": not meta.get("left_at"),
            "mode": store.chat_mode(scope, chat_id),
            "member_count": len(store.chat_members(scope, chat_id)),
            "requires_mention": store.mention_override(scope, chat_id)
            if callable(getattr(store, "mention_override", None)) else None,
        }}
    if scope == "dm" and callable(getattr(store, "chats_with_member", None)):
        return {"in_groups": [{"id": c.get("id"), "name": c.get("name") or ""}
                              for c in store.chats_with_member(chat_id)]}
    return {}


class ApprovePendingBody(BaseModel):
    added_by: Optional[str] = None


@router.post("/pending/{id}/approve")
@_as_web
def approve_pending(id: str, payload: Optional[ApprovePendingBody] = None):
    """Approve a pending attempt — add it to the allowlist.

    **Idempotent 200**: an already-approved or unknown id is still a clean 200
    (the attempt is resolved either way), NOT a 404. Returns ``{"ok": True,
    ...result}`` where ``result`` is whatever the store's ``approve_pending``
    reports (typically ``{approved, scope?, id, reason?}``). A store-level
    policy refusal (``WhitelistError``) maps to 409.
    """
    added_by = ((payload.added_by if payload else None) or "dashboard")
    store = _get_store()
    WhitelistError = _whitelist_error_cls()
    try:
        result = store.approve_pending(id, added_by=added_by)
    except Exception as exc:
        if WhitelistError is not None and isinstance(exc, WhitelistError):
            raise HTTPException(status_code=409, detail=str(exc))
        log.warning("pending approve failed: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc))
    out = {"ok": True}
    if isinstance(result, dict):
        out.update(result)
    else:
        out["result"] = result
    return out


@router.post("/pending/{id}/ignore")
@_as_web
def ignore_pending(id: str):
    """Ignore a pending attempt — drop it from the queue without allowlisting.

    Idempotent 200: whether the id was queued (dropped now) or already gone,
    the desired end state holds. Returns ``{"ok": True, "ignored": True,
    "id": id}``.
    """
    store = _get_store()
    WhitelistError = _whitelist_error_cls()
    try:
        store.ignore_pending(id)
    except Exception as exc:
        if WhitelistError is not None and isinstance(exc, WhitelistError):
            raise HTTPException(status_code=409, detail=str(exc))
        log.warning("pending ignore failed: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "ignored": True, "id": id}


# ---------------------------------------------------------------------------
# Authorization-change requests — the web console is always an approval channel
# ---------------------------------------------------------------------------

@router.get("/requests")
def list_requests(status: Optional[str] = "pending"):
    """Queued authorization changes (group commands / agent tool) with a readable description each:
    ``{"requests": [{id, action, scope, chat_id, chat_name, status, created_at, expires_at, text, ...}]}``.
    ``status=all`` includes the last week's settled ones."""
    store = _get_store()
    lister = getattr(store, "list_requests", None)
    if lister is None:
        return {"requests": []}
    rows = lister(None if status == "all" else status)
    try:
        authz = _authz_module()
        channels = authz.card_channels(store) if hasattr(authz, "card_channels") else ["web"]
        for row in rows:
            row["text"] = authz.describe(store, row)
            row["summary"] = authz.action_line(store, row)
            if row.get("status") == "pending":
                if hasattr(authz, "change_diff"):
                    row.update(authz.change_diff(store, row))
                row["channels"] = channels
    except Exception as exc:
        log.warning("authz describe failed: %s", exc)
    return {"requests": rows}


def _decide_request(id: str, approve: bool):
    store = _get_store()
    try:
        authz = _authz_module()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"authz requests unavailable: {exc}")
    done, message = authz.decide(store, id, approve, actor="dashboard", channel="web")
    if not done:
        raise HTTPException(status_code=409, detail=message)
    return {"ok": True, "id": id, "message": message}


@router.post("/requests/{id}/approve")
def approve_request(id: str):
    """Confirm a queued change and apply it (409 when it is no longer pending)."""
    return _decide_request(id, True)


@router.post("/requests/{id}/reject")
def reject_request(id: str):
    """Reject a queued change (409 when it is no longer pending)."""
    return _decide_request(id, False)


@router.get("/ignored")
def list_ignored():
    """Sources an admin chose to ignore: ``{"ignored": [{platform, source_type, id, name, ..., ignored_at}]}``."""
    store = _get_store()
    lister = getattr(store, "list_ignored", None)
    return {"ignored": list(lister() if lister else [])}


class RestoreBody(BaseModel):
    to_pending: bool = False


@router.post("/ignored/{id}/restore")
@_as_web
def restore_ignored(id: str, payload: Optional[RestoreBody] = None):
    """Undo an ignore (idempotent 200). By default the source's next message notifies admins and queues
    again; ``{"to_pending": true}`` puts it straight back in the pending queue (undo right after ignoring)."""
    store = _get_store()
    undo = getattr(store, "unignore", None)
    if undo is None:
        raise HTTPException(status_code=501, detail="store does not support unignore")
    if payload is not None and payload.to_pending:
        return {"ok": True, "restored": bool(undo(id, back_to_pending=True)), "id": id, "to_pending": True}
    return {"ok": True, "restored": bool(undo(id)), "id": id}


# ---------------------------------------------------------------------------
# GET /audit — every authorization change of the last 7 days
# ---------------------------------------------------------------------------

_CHANNEL_WORD = {"web": "Web console", "line": "LINE", "telegram": "Telegram", "discord": "Discord",
                 "system": "LINE 事件"}
_ORIGIN_WORD = {"group_command": "LINE 群內指令", "agent_tool": "助理工具"}


@router.get("/audit")
def list_audit():
    """Merged, newest-first log: confirmed/rejected/expired requests plus direct changes and LINE events.

    ``{"entries": [{at, kind: "request"|"direct"|"event", result: "approved"|"rejected"|"expired"|"done",
    text, channel, channel_label, actor, origin_label, request_id?, outcome?}]}``"""
    store = _get_store()
    entries: list[dict] = []
    lister = getattr(store, "list_audit", None)
    for row in (lister() if callable(lister) else []):
        channel = row.get("channel") or "system"
        entries.append({
            "at": row.get("at"), "kind": "event" if channel == "system" else "direct", "result": "done",
            "text": row.get("text", ""), "channel": channel, "channel_label": _CHANNEL_WORD.get(channel, channel),
            "actor": row.get("actor", ""), "origin_label": _CHANNEL_WORD.get(channel, channel),
            "scope": row.get("scope", ""), "id": row.get("id", ""),
        })
    req_lister = getattr(store, "list_requests", None)
    try:
        authz = _authz_module()
    except Exception:
        authz = None
    for req in (req_lister(None) if callable(req_lister) else []):
        status = req.get("status")
        if status not in ("approved", "rejected", "expired"):
            continue
        name = req.get("chat_name") or ""
        summary = authz.action_line(store, req) if authz is not None else str(req.get("action", ""))
        channel = req.get("decided_via") or ""
        entries.append({
            "at": req.get("decided_at") or req.get("expires_at") or req.get("created_at"),
            "kind": "request", "result": status, "request_id": req.get("id"),
            "text": (name + "：" if name else "") + summary,
            "channel": channel, "channel_label": _CHANNEL_WORD.get(channel, channel) if channel else "",
            "actor": req.get("decided_by") or "",
            "origin_label": _ORIGIN_WORD.get(req.get("origin", ""), req.get("origin", "")) + (
                f"（{req['requested_by_name']}）" if req.get("requested_by_name") else ""),
            "outcome": req.get("result") or "",
            "scope": req.get("scope", ""), "id": req.get("chat_id", ""),
        })
    entries.sort(key=lambda e: float(e.get("at") or 0), reverse=True)
    return {"entries": entries}


# ---------------------------------------------------------------------------
# Chats the bot left, per-entry details, LINE admins
# ---------------------------------------------------------------------------

@router.get("/left")
def list_left():
    """Groups/rooms the bot was removed from (not authorized now). Re-approve with ``POST /whitelist`` — the
    kept member mode comes back with it. ``{"left": [{scope, id, name, note, left_at, mode, member_count}]}``"""
    store = _get_store()
    lister = getattr(store, "list_left", None)
    return {"left": list(lister() if lister else [])}


class EntryBody(BaseModel):
    name: Optional[str] = None
    note: Optional[str] = None
    # "inherit" (follow the global setting) | true | false; omitted = unchanged
    requires_mention: Any = None


@router.post("/entry/{scope}/{id}")
@_as_web
def update_entry(scope: str, id: str, payload: EntryBody):
    """Edit an entry's name / note, and (groups/rooms) its own @mention rule."""
    if scope not in VALID_SCOPES:
        raise HTTPException(status_code=400, detail=f"scope must be one of {VALID_SCOPES}")
    store = _get_store()
    WhitelistError = _whitelist_error_cls()
    store_scope = _store_scope(scope)
    try:
        if payload.name is not None or payload.note is not None:
            store.set_entry_info(store_scope, id, name=payload.name, note=payload.note)
        rm = payload.requires_mention
        if rm is not None:
            if rm == "inherit":
                store.set_requires_mention(store_scope, id, None)
            elif isinstance(rm, bool):
                store.set_requires_mention(store_scope, id, rm)
            else:
                raise HTTPException(status_code=400, detail='requires_mention must be true, false or "inherit"')
    except HTTPException:
        raise
    except Exception as exc:
        if WhitelistError is not None and isinstance(exc, WhitelistError):
            raise HTTPException(status_code=400, detail=str(exc))
        log.warning("entry update failed: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "scope": scope, "id": id}


@router.get("/admins")
def get_admins():
    """LINE admins (``platforms.line.admins``)."""
    store = _get_store()
    getter = getattr(store, "admins", None)
    return {"admins": list(getter() if getter else [])}


# Admins change one at a time, never as a whole list: a page holding a stale or empty list cannot wipe it.

def _admin_change(change) -> list:
    """Run one admin mutation; a store refusal (bad id, last admin, unreadable config) is a 400."""
    WhitelistError = _whitelist_error_cls()
    try:
        return change()
    except Exception as exc:
        if not (WhitelistError is not None and isinstance(exc, WhitelistError)):
            log.warning("admin change failed: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/admins/{id}")
@_as_web
def add_admin(id: str):
    """Add one LINE admin (LINE userId). Idempotent; returns the resulting list."""
    store = _get_store()
    return {"ok": True, "admins": _admin_change(lambda: store.add_admin(id))}


@router.delete("/admins/{id}")
@_as_web
def remove_admin(id: str):
    """Remove one LINE admin. Idempotent; 400 when it is the last one."""
    store = _get_store()
    return {"ok": True, "admins": _admin_change(lambda: store.remove_admin(id))}


# ---------------------------------------------------------------------------
# Settings panel — config-backed settings, card_admins, env (read-only)
# ---------------------------------------------------------------------------
#
# Same lazy store import + auth as the rest. Three surfaces:
#   GET  /settings              → settings + card_admins + env(counts) + schema
#   POST /settings/{key}        → store.set_setting(key, value)   (409 if non-editable)
#   POST|DELETE /card-admins/{platform}/{id} → store.add_card_admin / remove_card_admin
#
# SECURITY: the env view NEVER reads or returns any *_TOKEN / *_SECRET / *_KEY.
# For LINE_ALLOWED_* we surface only the COUNT of comma-separated ids, never the
# raw ids. LINE_ALLOW_ALL_USERS is a plain boolean flag, shown as its literal
# string value.

# Card-admin platforms the Settings panel manages.
_CARD_ADMIN_PLATFORMS = ("line", "telegram", "discord")

# Hard-coded documentation of every config setting + env item. `source` marks
# where the value lives; `hot_reload` is True for config (the store re-reads the
# live config on every call) and False for env (needs a gateway restart).
_SETTINGS_SCHEMA = [
    {"key": "requires_mention", "label": "需要 @提及才回應 / Requires @mention",
     "source": "config", "hot_reload": True, "default": True, "type": "bool"},
    {"key": "observe_unmentioned", "label": "觀察未提及訊息 / Observe unmentioned",
     "source": "config", "hot_reload": True, "default": True, "type": "bool"},
    {"key": "allow_all_users", "label": "允許所有使用者(DM) / Allow all users",
     "source": "config", "hot_reload": True, "default": False, "type": "bool"},
    {"key": "retention_days", "label": "媒體保留天數 / Media retention (days)",
     "source": "config", "hot_reload": True, "default": 3, "type": "int"},
    {"key": "media_backfill_window_minutes",
     "label": "媒體回溯時間窗(分) / Media backfill window (min)",
     "source": "config", "hot_reload": True, "default": 1, "type": "int"},
    {"key": "approval_channels",
     "label": "可確認授權變更的平台 / Approval channels（Web console 一律可以）",
     "source": "config", "hot_reload": True, "default": {"line": True, "telegram": True, "discord": True},
     "type": "channels"},
    {"key": "unauthorized_notify", "label": "未授權通知對象 / Unauthorized notify target",
     "source": "config", "hot_reload": True, "default": None, "type": "text"},
    {"key": "media", "label": "媒體類型保留/丟棄 / Media keep/drop types",
     "source": "config", "hot_reload": True,
     "default": {"keep_types": ["image", "file"], "drop_types": ["video", "audio"]},
     "type": "list"},
    {"key": "LINE_ALLOW_ALL_USERS", "label": "允許所有使用者(env) / Allow all users (env)",
     "source": "env", "hot_reload": False, "default": None, "type": "text"},
    {"key": "LINE_ALLOWED_USERS", "label": "已授權使用者數 / Allowed users (count)",
     "source": "env", "hot_reload": False, "default": None, "type": "int"},
    {"key": "LINE_ALLOWED_GROUPS", "label": "已授權群組數 / Allowed groups (count)",
     "source": "env", "hot_reload": False, "default": None, "type": "int"},
    {"key": "LINE_ALLOWED_ROOMS", "label": "已授權聊天室數 / Allowed rooms (count)",
     "source": "env", "hot_reload": False, "default": None, "type": "int"},
]


def _env_view() -> dict:
    """Masked env view for the Settings panel.

    Only LINE_ALLOW_ALL_USERS (a boolean flag, safe as-is) and the *counts* of
    the comma-separated LINE_ALLOWED_* overlays are surfaced — never the raw ids,
    and never any *_TOKEN / *_SECRET / *_KEY value (none are read here at all).
    """
    _sync_env()
    return {
        "LINE_ALLOW_ALL_USERS": os.getenv("LINE_ALLOW_ALL_USERS"),
        "LINE_ALLOWED_USERS_count": len(_parse_env_ids("LINE_ALLOWED_USERS")),
        "LINE_ALLOWED_GROUPS_count": len(_parse_env_ids("LINE_ALLOWED_GROUPS")),
        "LINE_ALLOWED_ROOMS_count": len(_parse_env_ids("LINE_ALLOWED_ROOMS")),
    }


# Hermes' own per-platform user allowlists. The Settings panel offers them as one-tap suggestions for the
# card-admin lists; they are never trusted as admins on their own (being allowed to chat with the bot is not
# the same as being allowed to change who may use it).
_PLATFORM_ALLOWED_USERS_ENV = {"telegram": "TELEGRAM_ALLOWED_USERS", "discord": "DISCORD_ALLOWED_USERS"}


def _hermes_env_value(name: str) -> str:
    """``name`` from the process env, else from ``$HERMES_HOME/.env`` (only that one key is read)."""
    value = os.getenv(name)
    if value:
        return value
    try:
        from hermes_constants import get_hermes_home
        env_file = get_hermes_home() / ".env"
        for line in env_file.read_text(encoding="utf-8").splitlines():
            key, sep, val = line.strip().partition("=")
            if sep and key.strip().removeprefix("export ").strip() == name:
                return val.strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


def _platform_suggestions() -> dict:
    out = {}
    for platform, var in _PLATFORM_ALLOWED_USERS_ENV.items():
        ids = [p.strip() for p in _hermes_env_value(var).split(",") if p.strip() and p.strip() != "*"]
        out[platform] = {"source": var, "ids": list(dict.fromkeys(ids))}
    return out


@router.get("/settings")
def get_settings():
    """Return everything the Settings panel needs to render.

    Shape::

        {"settings": {...},          # store.get_settings()
         "card_admins": {...},       # store.card_admins()
         "env": {LINE_ALLOW_ALL_USERS, LINE_ALLOWED_*_count},  # counts only
         "schema": [...]}            # hard-coded field docs

    The ``env`` block is deliberately count-only; no token/secret is read.
    """
    store = _get_store()
    try:
        settings = store.get_settings()
    except Exception as exc:
        log.warning("settings load failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"settings load failed: {exc}")

    card_admins = {}
    getter = getattr(store, "card_admins", None)
    if callable(getter):
        try:
            card_admins = getter() or {}
        except Exception as exc:
            log.warning("card_admins load failed: %s", exc)
            card_admins = {}

    admins_getter = getattr(store, "admins", None)
    return {
        "settings": settings,
        "admins": list(admins_getter() if callable(admins_getter) else []),
        "card_admins": card_admins,
        "env": _env_view(),
        "suggestions": _platform_suggestions(),
        "schema": [dict(s) for s in _SETTINGS_SCHEMA],
    }


class SetSettingBody(BaseModel):
    value: Any = None


def _coerce_setting(key: str, value: Any) -> Any:
    """Coerce an incoming JSON value to the type the store expects for ``key``.

    Bools accept true/false and common truthy/falsey strings; retention_days is
    an int; everything else passes through. Coercion failures raise a 400.
    """
    bool_keys = {"requires_mention", "observe_unmentioned", "allow_all_users"}
    if key in bool_keys:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if key == "approval_channels":
        if not isinstance(value, dict):
            raise HTTPException(status_code=400, detail="approval_channels must be an object")
        allowed = ("line", "telegram", "discord")
        return {k: bool(value.get(k)) for k in allowed if k in value}
    if key == "retention_days":
        try:
            return int(value)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="retention_days must be an integer")
    if key == "media_backfill_window_minutes":
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="media_backfill_window_minutes must be an integer")
        if n < 0:
            raise HTTPException(status_code=400, detail="media_backfill_window_minutes must be >= 0")
        return n
    return value


@router.post("/settings/{key}")
@_as_web
def set_setting(key: str, payload: SetSettingBody):
    """Write a single editable config setting via the store.

    Coerces the value to a sensible type, then calls ``store.set_setting``. A
    non-editable key raises ``WhitelistError`` in the store, mapped to 409.
    """
    store = _get_store()
    WhitelistError = _whitelist_error_cls()
    value = _coerce_setting(key, payload.value)
    try:
        store.set_setting(key, value)
    except Exception as exc:
        if WhitelistError is not None and isinstance(exc, WhitelistError):
            raise HTTPException(status_code=409, detail=str(exc))
        log.warning("set_setting %s failed: %s", key, exc)
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "key": key, "value": value}


def _check_card_platform(platform: str) -> None:
    if platform not in _CARD_ADMIN_PLATFORMS:
        raise HTTPException(status_code=400, detail=f"platform must be one of {_CARD_ADMIN_PLATFORMS}")


@router.post("/card-admins/{platform}/{id}")
@_as_web
def add_card_admin(platform: str, id: str):
    """Add one card admin on ``platform`` (line|telegram|discord, else 400). Idempotent."""
    _check_card_platform(platform)
    store = _get_store()
    return {"ok": True, "platform": platform, "ids": _admin_change(lambda: store.add_card_admin(platform, id))}


@router.delete("/card-admins/{platform}/{id}")
@_as_web
def remove_card_admin(platform: str, id: str):
    """Remove one card admin on ``platform``. Idempotent."""
    _check_card_platform(platform)
    store = _get_store()
    return {"ok": True, "platform": platform, "ids": _admin_change(lambda: store.remove_card_admin(platform, id))}


# ---------------------------------------------------------------------------
# GET /records  — LINE communication records (reuses SessionDB)
# ---------------------------------------------------------------------------

_LINE_KEY_PREFIX = "line:"


def _is_line_session_key(key: Any) -> bool:
    """True for LINE session keys.

    Keys look like ``agent:main:line:group:C…`` — the platform is a *middle*
    segment, not a prefix. Match the ``:line:`` segment (and tolerate a bare
    ``line:`` prefix for any simple/legacy keys). The old ``startswith("line:")``
    check matched nothing, so the records panel always showed "No LINE sessions".
    """
    k = str(key or "")
    return ":line:" in k or k.startswith(_LINE_KEY_PREFIX)


@router.get("/records")
def list_records(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    session_id: Optional[str] = Query(
        None, description="If set, return this session's messages instead of the list",
    ),
):
    """List LINE communication records, or one session's messages.

    Reuses the SAME data layer the core ``/api/sessions`` endpoints use
    (``hermes_state.SessionDB``) rather than looping back over HTTP. Rows are
    filtered to ``session_key`` values beginning with ``line:``.

    * Without ``session_id``: returns ``{"records": [...], "count": N}`` — a
      list of LINE sessions (id, key, title, timestamps, message_count).
    * With ``session_id``: returns ``{"session_id": sid, "messages": [...]}``
      mirroring ``GET /api/sessions/{id}/messages``.
    """
    try:
        from hermes_state import SessionDB
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail=f"session store unavailable: {exc}",
        )

    db = SessionDB()
    try:
        # Per-session messages view.
        if session_id:
            sid = db.resolve_session_id(session_id)
            if not sid:
                raise HTTPException(status_code=404, detail="session not found")
            try:
                sid = db.resolve_resume_session_id(sid)
            except Exception:
                pass
            messages = db.get_messages(sid)
            return {"session_id": sid, "messages": messages}

        # Pull a generous page of recent sessions, then keep only LINE ones.
        # We over-fetch (limit+offset from the LINE subset) by scanning a
        # wider window because list_sessions_rich can't filter on
        # session_key directly; LINE traffic is a small slice of all
        # sessions so a bounded scan is fine for a dashboard.
        rows = db.list_sessions_rich(
            limit=max(limit + offset, limit) * 4,
            offset=0,
            order_by_last_active=True,
        )
        line_rows = [
            r for r in rows
            if _is_line_session_key(r.get("session_key"))
        ]
        page = line_rows[offset: offset + limit]
        records = [
            {
                "session_id": r.get("session_id") or r.get("id"),
                "session_key": r.get("session_key"),
                "title": r.get("title"),
                "started_at": r.get("started_at"),
                "last_active": r.get("last_active"),
                "ended_at": r.get("ended_at"),
                "message_count": r.get("message_count"),
                "source": r.get("source"),
            }
            for r in page
        ]
        return {
            "records": records,
            "count": len(records),
            "total_line_sessions": len(line_rows),
            "limit": limit,
            "offset": offset,
        }
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("records query failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"records query failed: {exc}")
    finally:
        try:
            db.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# GET /resolve  — LINE display-name resolution (independent of the adapter)
# ---------------------------------------------------------------------------
#
# Runs in the web_server process, so we read the channel access token here and
# call the LINE Messaging API directly. Small in-memory TTL cache keeps the
# UI snappy and avoids hammering LINE when a records table renders many ids.

_RESOLVE_TTL_SECONDS = 600  # 10 minutes
# key: (type, id) -> (expires_at_epoch, name)
_resolve_cache: dict[tuple[str, str], tuple[float, str]] = {}


def _line_channel_access_token() -> Optional[str]:
    """Resolve the LINE channel access token, mirroring the adapter's order.

    Env var (``LINE_CHANNEL_ACCESS_TOKEN``) wins over the config value at
    ``platforms.line.channel_access_token`` — exactly what
    ``plugins/platforms/line/adapter.py`` does. Returns ``None`` when neither
    is set.
    """
    tok = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
    if tok:
        return tok
    try:
        from hermes_cli.config import load_config
        cfg = load_config() or {}
        return (
            (cfg.get("platforms", {}) or {})
            .get("line", {})
            .get("channel_access_token")
        ) or None
    except Exception:
        return None


@router.get("/resolve")
async def resolve_name(
    type: str = Query(..., description="user or group"),
    id: str = Query(..., description="LINE user id (U...) or group id (C...)"),
):
    """Resolve a LINE user/group id to its display name.

    ``type=user``  → GET https://api.line.me/v2/bot/profile/{id}   (displayName)
    ``type=group`` → GET https://api.line.me/v2/bot/group/{id}/summary (groupName)

    Cached for ``_RESOLVE_TTL_SECONDS``. On any failure (no token, network
    error, non-200) the raw id is returned as ``name`` with ``resolved=False``
    so the UI always has a label. ``cached`` marks a cache hit.
    """
    if type not in ("user", "group"):
        raise HTTPException(status_code=400, detail="type must be 'user' or 'group'")
    ident = (id or "").strip()
    if not ident:
        raise HTTPException(status_code=400, detail="id is required")

    now = time.time()
    cache_key = (type, ident)
    hit = _resolve_cache.get(cache_key)
    if hit and hit[0] > now:
        return {"type": type, "id": ident, "name": hit[1], "resolved": True, "cached": True}

    token = _line_channel_access_token()
    if not token:
        # No token configured — fall back to the raw id.
        return {"type": type, "id": ident, "name": ident, "resolved": False, "cached": False}

    if type == "user":
        url = f"https://api.line.me/v2/bot/profile/{ident}"
        name_field = "displayName"
    else:
        url = f"https://api.line.me/v2/bot/group/{ident}/summary"
        name_field = "groupName"

    try:
        import httpx

        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                url, headers={"Authorization": f"Bearer {token}"},
            )
        if resp.status_code == 200:
            name = resp.json().get(name_field) or ident
            _resolve_cache[cache_key] = (now + _RESOLVE_TTL_SECONDS, name)
            return {"type": type, "id": ident, "name": name, "resolved": True, "cached": False}
        log.debug("LINE resolve %s %s -> HTTP %s", type, ident, resp.status_code)
    except Exception as exc:
        log.debug("LINE resolve %s %s failed: %s", type, ident, exc)

    # Fallback: echo the id.
    return {"type": type, "id": ident, "name": ident, "resolved": False, "cached": False}
