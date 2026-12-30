"""LINE whitelist subsystem — persistent access-control store (Phase 1).

The :class:`WhitelistStore` is the single source of truth for LINE access
control. It is shared verbatim by the Dashboard REST routes and the agent
approval tool, so the public method signatures below are contractual — do
not change them without coordinating every caller.

Design invariants
-----------------
* **Hot reload.** Every query re-reads the live config through the injected
  ``loader`` (defaults to :func:`hermes_cli.config.load_config`, which
  invalidates its cache on file ``(mtime_ns, size)`` change). The store keeps
  **no** long-lived snapshot of the whitelist.
* **Scope isolation.** ``dm``/``group``/``room`` map to disjoint config lists
  (``whitelist.users`` / ``whitelist.groups`` / ``whitelist.rooms``). An id
  present in one scope grants nothing in another.
* **Defensive defaults.** Missing config keys degrade to empty structures,
  never raise. Only explicit contract violations (admin no-delete, bad scope)
  raise :class:`WhitelistError`.
* **No write on top of an unreadable config.** Every mutation is a read-modify-write
  of a whole list, so a config that could not be read (seen as empty) must never be
  written back: ``_write_field`` raises :class:`WhitelistError` instead.

Config schema lives under ``platforms.line`` — see the subsystem spec.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import functools
import importlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

__all__ = ["WhitelistError", "WhitelistStore"]

logger = logging.getLogger(__name__)


# scope -> whitelist list key
_SCOPE_TO_LISTKEY: Dict[str, str] = {
    "dm": "users",
    "group": "groups",
    "room": "rooms",
}

# source_type (used by is_allowed) -> whitelist list key
_SOURCETYPE_TO_LISTKEY: Dict[str, str] = {
    "dm": "users",
    "group": "groups",
    "room": "rooms",
}

# scope -> meta bucket key
_SCOPE_TO_METAKEY: Dict[str, str] = {
    "dm": "users",
    "group": "groups",
    "room": "rooms",
}

# LINE id prefix -> store scope. Fallback for pending entries that predate the
# ``source_type`` field (e.g. a legacy ``unauthorized_seen`` row written before
# the pending-queue feature): U… = user/DM, C… = group, R… = room.
_ID_PREFIX_TO_SCOPE: Dict[str, str] = {"U": "dm", "C": "group", "R": "room"}


_CONFIG_UNREADABLE = "讀不到 Hermes 的 config.yaml（檔案損壞或無法開啟）"
_CONFIG_FILE_CHECK: Dict[str, tuple] = {}  # path -> ((mtime_ns, size), problem)


def _yaml_module():
    """The YAML module this Hermes ships: ``hermes_yaml`` (its environment has no PyYAML), or PyYAML on an older
    one. ``None`` when neither imports."""
    for name in ("hermes_yaml", "yaml"):
        try:
            return importlib.import_module(name)
        except ImportError:
            continue
    return None


def _config_file_problem(path: Path) -> str:
    """``_CONFIG_UNREADABLE`` when ``path`` exists but cannot be read as a YAML mapping, else ``""``.
    Hermes' own ``load_config`` hides this by serving defaults or the last good copy."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return ""
    except OSError:
        return _CONFIG_UNREADABLE
    sig = (st.st_mtime_ns, st.st_size)
    cached = _CONFIG_FILE_CHECK.get(str(path))
    if cached is not None and cached[0] == sig:
        return cached[1]
    yaml = _yaml_module()
    if yaml is None:  # cannot check: an extra guard must not take the console and every write down with it
        logger.warning("LINE whitelist: no YAML module to check %s with; skipping the check", path)
        return ""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return _CONFIG_UNREADABLE  # may be transient: not cached
    except ValueError:  # not UTF-8
        text = None
    try:
        data = yaml.safe_load(text) if text is not None else False
    except Exception:  # the error types differ between the YAML modules; any of them means it does not parse
        problem = _CONFIG_UNREADABLE
    else:
        problem = "" if data is None or isinstance(data, dict) else _CONFIG_UNREADABLE
    _CONFIG_FILE_CHECK[str(path)] = (sig, problem)
    return problem


def _infer_scope_from_id(source_id: str) -> str:
    """Best-effort scope from a LINE id prefix; '' if unrecognised."""
    return _ID_PREFIX_TO_SCOPE.get((source_id or "")[:1].upper(), "")

_MEMBER_SCOPES = frozenset({"group", "room"})
_MODE_ALL = "all"
_MODE_MEMBERS = "members"

_DEFAULT_RETENTION_DAYS = 3
_DEFAULT_REQUIRES_MENTION = True


class WhitelistError(Exception):
    """Raised on contract violations (bad scope, admin no-delete, etc.)."""


# Keys that are runtime *state* (written as traffic arrives), not settings. They live in a JSON file next to
# config.yaml so an unauthorized sender or a new group member never rewrites config.yaml.
STATE_FILE_NAME = "line_whitelist_state.json"
STATE_KEYS = ("unauthorized_seen", "known_members", "authz_requests", "authz_audit")


class FileState:
    """``{key: value}`` JSON file shared by the gateway and the dashboard (separate processes).

    Every change is a read-modify-write of ONE key under an exclusive ``flock`` on a sibling ``.lock`` file,
    and the file is replaced atomically (``os.replace``), so concurrent writers never lose each other's
    updates and readers (which do not lock) never see a torn file.

    A file that exists but does not parse is never silently treated as empty on write: it is moved aside to
    ``<name>.corrupt-<unix time>`` (and logged) before a fresh file is started, so the data can be
    recovered by hand."""

    def __init__(self, path: Optional[os.PathLike] = None) -> None:
        self._path = Path(path) if path else None

    @property
    def path(self) -> Path:
        if self._path is None:
            try:
                from hermes_constants import get_hermes_home

                home = Path(get_hermes_home())
            except Exception:
                home = Path(os.getenv("HERMES_HOME") or Path.home() / ".hermes")
            self._path = home / STATE_FILE_NAME
        return self._path

    def _read(self) -> Optional[Dict[str, Any]]:
        """Parsed contents; ``{}`` when missing; ``None`` when present but unreadable/corrupt."""
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError:
            logger.error("LINE whitelist state: cannot read %s", self.path, exc_info=True)
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def load(self) -> Dict[str, Any]:
        data = self._read()
        if data is None:
            logger.error("LINE whitelist state: %s is corrupt; reading it as empty until the next write "
                         "moves it aside", self.path)
            return {}
        return data

    def update(self, key: str, mutate: Callable[[Dict[str, Any]], Any],
               seed: Optional[Callable[[], Dict[str, Any]]] = None) -> Any:
        """Apply ``mutate`` to ``data[key]`` (a dict, created from ``seed()`` or ``{}`` when absent) under the
        lock and persist. Returns what ``mutate`` returns."""
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_name(path.name + ".lock"), "a+") as lock:
            try:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX)
            except ImportError:  # pragma: no cover - non-POSIX host: best effort
                pass
            data = self._read()
            if data is None:
                backup = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
                os.replace(path, backup)
                logger.error("LINE whitelist state: %s was corrupt; moved it to %s and started a new file",
                             path, backup)
                data = {}
            current = data.get(key)
            if not isinstance(current, dict):
                current = (seed() if seed else {}) if key not in data else {}
            result = mutate(current)
            data[key] = current
            fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".line_whitelist_state.")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
            return result


class ConfigState:
    """State kept inside the config backend itself (``platforms.line.<key>``) — the pre-state-file layout.

    Used when a test injects a config ``loader``/``writer`` without a state backend, so a hermetic store
    keeps everything in its one fake."""

    def __init__(self, store: "WhitelistStore") -> None:
        self._store = store

    def load(self) -> Dict[str, Any]:
        line = self._store._line_config()
        return {k: line[k] for k in STATE_KEYS if k in line}

    def update(self, key: str, mutate: Callable[[Dict[str, Any]], Any],
               seed: Optional[Callable[[], Dict[str, Any]]] = None) -> Any:
        data = self.load()
        current = data.get(key) if isinstance(data.get(key), dict) else (seed() if seed else {})
        result = mutate(current)
        self._store._write_field(key, current)
        return result


class WhitelistStore:
    """Access-control store for the LINE platform.

    Parameters
    ----------
    config_path:
        Optional path hint. Retained for API symmetry / logging; the actual
        read path is the injected ``loader`` (or the default global loader,
        which resolves the path itself). Not used to bypass the loader.
    loader:
        Zero-arg callable returning the full config dict. Defaults to
        :func:`hermes_cli.config.load_config`. Injected in tests to avoid
        touching the real config and to defeat mtime caching.
    writer:
        Optional ``(field_key, value) -> None`` callable used to persist a
        single ``platforms.line.<field_key>``. Defaults to a thin wrapper over
        :func:`hermes_cli.config.write_platform_config_field`. Injected in
        tests so mutations land in the same fake config the loader reads.
        (Keyword-only extension to the spec's ``__init__``; all query/mutation
        signatures are unchanged.)
    """

    def __init__(
        self,
        config_path: Optional[str] = None,
        *,
        loader: Optional[Callable[[], Dict[str, Any]]] = None,
        writer: Optional[Callable[[str, Any], None]] = None,
        state: Any = None,
    ) -> None:
        self._config_path = config_path
        self._loader = loader
        self._writer = writer
        # Runtime state backend (``load() -> dict`` / ``write(key, value)``): the JSON state file by
        # default; the injected config fake when a test injects one and no state backend.
        if state is None:
            state = ConfigState(self) if (loader is not None or writer is not None) else FileState()
        self._state = state
        self._load_failed = False  # the latest config read raised (and was served as empty)

    # ------------------------------------------------------------------
    # config access
    # ------------------------------------------------------------------
    def _load(self) -> Dict[str, Any]:
        loader = self._loader
        if loader is None:
            from hermes_cli.config import load_config

            loader = load_config
        try:
            cfg = loader() or {}
        except Exception:
            self._load_failed = True
            return {}
        self._load_failed = False
        return cfg if isinstance(cfg, dict) else {}

    def config_problem(self) -> str:
        """Why the config cannot be trusted right now, or ``""`` when it reads fine.

        Reads degrade to empty (or, inside Hermes, to its defaults / last good copy), which is right for the
        gate but indistinguishable from "nothing configured". Callers that show or rewrite the lists ask here."""
        if self._loader is not None:
            self._load()
            return _CONFIG_UNREADABLE if self._load_failed else ""
        try:
            from hermes_cli.config import get_config_path
        except ImportError:
            return ""
        return _config_file_problem(Path(get_config_path()))

    def _line_config(self) -> Dict[str, Any]:
        cfg = self._load()
        platforms = cfg.get("platforms")
        if not isinstance(platforms, dict):
            return {}
        line = platforms.get("line")
        return line if isinstance(line, dict) else {}

    def _write_field(self, field_key: str, value: Any) -> None:
        # ``_load_failed`` first: ``value`` was built from that read, even if the config is readable again.
        if self._load_failed or self.config_problem():
            raise WhitelistError(_CONFIG_UNREADABLE + "，為了不蓋掉原本的名單，這次沒有寫入")
        writer = self._writer
        if writer is None:
            from hermes_cli.config import write_platform_config_field

            def writer(fk: str, v: Any) -> None:  # noqa: E306
                write_platform_config_field("line", fk, v)

        writer(field_key, value)

    # ------------------------------------------------------------------
    # runtime state (unauthorized_seen, known_members) — see STATE_FILE_NAME
    # ------------------------------------------------------------------
    def _legacy_state(self, key: str) -> Dict[str, Any]:
        """The pre-state-file copy of ``key`` in config.yaml (``known_members`` was spread over meta)."""
        if key == "known_members":
            table: Dict[str, Any] = {}
            meta = self._meta()
            for scope in _MEMBER_SCOPES:
                for chat_id, entry in self._as_dict(meta.get(_SCOPE_TO_METAKEY[scope])).items():
                    rows = self._as_dict(self._as_dict(entry).get("known_members"))
                    if rows:
                        table[self._chat_key(scope, chat_id)] = rows
            return table
        return copy.deepcopy(self._as_dict(self._line_config().get(key)))

    def _state_get(self, key: str) -> Dict[str, Any]:
        """A state key, falling back to the legacy copy in config.yaml until the first state write."""
        data = self._state.load()
        if key in data:
            return self._as_dict(data.get(key))
        return self._legacy_state(key)

    def _state_update(self, key: str, mutate: Callable[[Dict[str, Any]], Any]) -> Any:
        """Locked read-modify-write of one state key; the first write migrates the legacy config copy."""
        result = self._state.update(key, mutate, seed=lambda: self._legacy_state(key))
        if not isinstance(self._state, ConfigState):
            try:
                self._retire_legacy(key)
            except WhitelistError as exc:  # the state itself is saved; the legacy copy goes on a later write
                logger.warning("LINE whitelist: legacy %s left in the config: %s", key, exc)
        return result

    def _retire_legacy(self, key: str) -> None:
        if key == "known_members":
            meta = self._meta()
            changed = False
            for scope in _MEMBER_SCOPES:
                bucket = self._as_dict(meta.get(_SCOPE_TO_METAKEY[scope]))
                for entry in bucket.values():
                    if isinstance(entry, dict) and entry.pop("known_members", None) is not None:
                        changed = True
            if changed:
                self._write_field("meta", meta)
        elif self._line_config().get(key) is not None:
            self._write_field(key, None)

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _as_dict(value: Any) -> Dict[str, Any]:
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _as_list(value: Any) -> list:
        return list(value) if isinstance(value, (list, tuple)) else []

    def _whitelist(self) -> Dict[str, Any]:
        return self._as_dict(self._line_config().get("whitelist"))

    def _meta(self) -> Dict[str, Any]:
        return self._as_dict(self._line_config().get("meta"))

    # ------------------------------------------------------------------
    # queries
    # ------------------------------------------------------------------
    def is_allowed(self, source_type: str, source_id: str) -> bool:
        """Return True if ``source_id`` is authorized for ``source_type``.

        ``source_type`` in {"dm","group","room"}. ``allow_all_users`` short
        circuits for *dm* sources only (it is a user-scope flag). Scope is
        isolated: a group id in ``whitelist.groups`` does not authorize a dm.
        """
        line = self._line_config()
        if source_type == "dm" and bool(line.get("allow_all_users", False)):
            return True
        list_key = _SOURCETYPE_TO_LISTKEY.get(source_type)
        if list_key is None:
            return False
        return source_id in self._as_list(self._whitelist().get(list_key))

    def requires_mention(self, group_id: str) -> bool:
        """Whether a group requires an @mention to engage the agent.

        Global default is ``platforms.line.requires_mention`` (falling back to
        True), overridable per chat via ``meta.groups|rooms[id].requires_mention``.
        """
        line = self._line_config()
        default = bool(line.get("requires_mention", _DEFAULT_REQUIRES_MENTION))
        meta = self._meta()
        for bucket in ("groups", "rooms"):  # a room (multi-person chat) takes the same per-chat override
            entry = self._as_dict(self._as_dict(meta.get(bucket)).get(group_id))
            if "requires_mention" in entry:
                return bool(entry["requires_mention"])
        return default

    def is_admin(self, user_id: str) -> bool:
        return user_id in self._as_list(self._line_config().get("admins"))

    def is_notify_target(self, platform: str, caller_id: str) -> bool:
        """True if ``caller_id`` is the configured ``unauthorized_notify``
        recipient on ``platform``.

        Interactive decision cards are delivered to (and tapped from) the
        *notify* platform — e.g. Telegram — so a button tap arrives with the
        Telegram user id, which will never match the LINE ``admins`` list.
        The person who RECEIVES the card is authorized to act on it, so the
        card callback treats the notify recipient as an admin for that platform.
        Target format: ``"telegram:123456789"`` (``"<platform>:<chat_id>"``).
        """
        if not caller_id:
            return False
        target = str(self._line_config().get("unauthorized_notify") or "")
        if ":" in target:
            p, cid = target.split(":", 1)
            return p == platform and cid == str(caller_id)
        return False

    def admins(self) -> list:
        """LINE admin userIds (``platforms.line.admins``): always allowed, may run group commands and confirm
        requests in their 1:1 chat with the bot."""
        return [str(a) for a in self._as_list(self._line_config().get("admins"))]

    def set_admins(self, ids: list) -> list:
        """Replace the LINE admin list (web console only). LINE userIds only; refuses an empty list so
        the LINE side can never be left without anyone allowed to confirm or run group commands."""
        clean = []
        for raw in ids or []:
            uid = str(raw).strip()
            if not uid:
                continue
            if not uid.startswith("U"):
                raise WhitelistError(f"not a LINE userId: {uid!r}")
            if uid not in clean:
                clean.append(uid)
        if not clean:
            raise WhitelistError("at least one LINE admin is required")
        self._write_field("admins", clean)
        return clean

    def add_admin(self, user_id: str) -> list:
        """Add one LINE admin to the list as it is now; returns the new list. Idempotent."""
        return self.set_admins(self.admins() + [user_id])

    def remove_admin(self, user_id: str) -> list:
        """Remove one LINE admin (idempotent); refuses to remove the last one."""
        current = self.admins()
        if user_id not in current:
            return current
        return self.set_admins([a for a in current if a != user_id])

    def card_admins(self) -> Dict[str, list]:
        """Per-platform admin id lists for interactive-card authorization.

        Shape: ``{"line": ["U…"], "telegram": ["123456789"], "discord": [...]}``
        under ``platforms.line.card_admins``. Managed from the Dashboard Settings
        panel. Empty/absent platforms fall back to the legacy checks.
        """
        raw = self._as_dict(self._line_config().get("card_admins"))
        return {k: self._as_list(v) for k, v in raw.items()}

    def set_card_admins(self, platform: str, ids: list) -> None:
        """Replace the admin id list for ``platform`` and persist."""
        table = self.card_admins()
        table[str(platform)] = [str(i).strip() for i in (ids or []) if str(i).strip()]
        self._write_field("card_admins", table)

    def add_card_admin(self, platform: str, user_id: str) -> list:
        """Add one card admin on ``platform``; returns that platform's new list. Idempotent."""
        user_id = str(user_id).strip()
        if not user_id:
            raise WhitelistError("empty card admin id")
        current = [str(i) for i in self.card_admins().get(str(platform), [])]
        if user_id not in current:
            current.append(user_id)
            self.set_card_admins(platform, current)
        return current

    def remove_card_admin(self, platform: str, user_id: str) -> list:
        """Remove one card admin on ``platform``; returns that platform's new list. Idempotent."""
        current = [str(i) for i in self.card_admins().get(str(platform), [])]
        kept = [i for i in current if i != str(user_id)]
        if kept != current:
            self.set_card_admins(platform, kept)
        return kept

    def is_card_admin(self, platform: str, caller_id: str) -> bool:
        """Admin check for interactive-card callbacks.

        Authorized if ``caller_id`` is in the per-platform ``card_admins`` table
        (the managed mechanism), OR a LINE whitelist admin, OR the configured
        notify recipient on the tapping ``platform`` (legacy fallbacks).
        """
        if not caller_id:
            return False
        if str(caller_id) in self.card_admins().get(str(platform), []):
            return True
        return self.is_admin(caller_id) or self.is_notify_target(platform, caller_id)

    # ------------------------------------------------------------------
    # managed settings (Dashboard Settings panel)
    # ------------------------------------------------------------------
    # Config keys the Settings panel may write (config-backed, hot-reload).
    _EDITABLE_SETTINGS = (
        "requires_mention", "unauthorized_notify", "retention_days",
        "observe_unmentioned", "allow_all_users", "media",
        "media_backfill_window_minutes", "approval_channels",
    )

    def get_settings(self) -> Dict[str, Any]:
        """Current values of the config-backed, Dashboard-editable settings."""
        line = self._line_config()
        try:
            backfill_min = float(line.get("media_backfill_window_minutes", 1))
        except (TypeError, ValueError):
            backfill_min = 1.0
        return {
            "requires_mention": bool(line.get("requires_mention", _DEFAULT_REQUIRES_MENTION)),
            "unauthorized_notify": line.get("unauthorized_notify"),
            "retention_days": int(line.get("retention_days", _DEFAULT_RETENTION_DAYS) or _DEFAULT_RETENTION_DAYS),
            "observe_unmentioned": bool(line.get("observe_unmentioned", True)),
            "allow_all_users": bool(line.get("allow_all_users", False)),
            # Backfill window (minutes) for pulling recently-observed group media
            # into a later @mention turn. 0 disables. Dashboard-editable.
            "media_backfill_window_minutes": backfill_min,
            "approval_channels": self.approval_channels(),
            "media": self._as_dict(line.get("media")) or {
                "keep_types": ["image", "file"], "drop_types": ["video", "audio"]
            },
        }

    # ------------------------------------------------------------------
    # authorization-change requests (confirmed on an approval channel)
    # ------------------------------------------------------------------
    # Platforms where an admin may confirm a request, besides the web console (always on — it is where these
    # switches live). Each still needs its admins configured: card_admins.<platform> (LINE also admins).
    APPROVAL_PLATFORMS = ("line", "telegram", "discord")
    REQUEST_TTL = 24 * 3600

    def approval_channels(self) -> Dict[str, bool]:
        raw = self._as_dict(self._line_config().get("approval_channels"))
        return {"web": True, **{p: bool(raw.get(p, True)) for p in self.APPROVAL_PLATFORMS}}

    def channel_enabled(self, channel: str) -> bool:
        return bool(self.approval_channels().get(channel, False))

    def create_request(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Queue an authorization change for confirmation; returns the stored request (with ``id``).

        An identical change still waiting is returned instead of queuing a duplicate."""
        import secrets

        now = time.time()
        sig = [request.get(k) for k in ("action", "scope", "chat_id")] + [sorted(request.get("user_ids") or [])]

        def mutate(table: Dict[str, Any]) -> Dict[str, Any]:
            for rid, old in list(table.items()):
                old = self._as_dict(old)
                if old.get("status") == "pending" and float(old.get("expires_at") or 0) <= now:
                    old["status"] = "expired"
                if old.get("status") != "pending" and now - float(old.get("created_at") or 0) > 7 * 86400:
                    table.pop(rid, None)  # keep a week of history
                    continue
                if old.get("status") == "pending" and [old.get(k) for k in ("action", "scope", "chat_id")] + [
                        sorted(old.get("user_ids") or [])] == sig:
                    return dict(old)
            rid = secrets.token_hex(4)
            while rid in table:
                rid = secrets.token_hex(4)
            row = {**request, "id": rid, "status": "pending", "created_at": now,
                   "expires_at": now + self.REQUEST_TTL}
            table[rid] = row
            return dict(row)

        return self._state_update("authz_requests", mutate)

    def get_request(self, request_id: str) -> Optional[Dict[str, Any]]:
        row = self._state_get("authz_requests").get(str(request_id or ""))
        if not isinstance(row, dict):
            return None
        row = dict(row)
        if row.get("status") == "pending" and float(row.get("expires_at") or 0) <= time.time():
            row["status"] = "expired"
        return row

    def list_requests(self, status: Optional[str] = "pending") -> list:
        rows = [self.get_request(rid) for rid in self._state_get("authz_requests")]
        rows = [r for r in rows if r and (status is None or r.get("status") == status)]
        rows.sort(key=lambda r: r.get("created_at") or 0, reverse=True)
        return rows

    def settle_request(self, request_id: str, status: str, *, actor: str, channel: str,
                       result: str = "") -> Optional[Dict[str, Any]]:
        """Move a request out of ``pending`` exactly once (first tap wins across every channel and process).

        Returns the request as it was claimed, or None when it is unknown, expired or already settled."""
        now = time.time()

        def mutate(table: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            row = self._as_dict(table.get(request_id))
            if row.get("status") != "pending":
                return None
            if float(row.get("expires_at") or 0) <= now:
                row["status"] = "expired"
                return None
            row.update(status=status, decided_by=actor, decided_via=channel, decided_at=now)
            if result:
                row["result"] = result
            return dict(row)

        return self._state_update("authz_requests", mutate)

    def note_request_result(self, request_id: str, result: str) -> None:
        self._state_update("authz_requests",
                           lambda table: self._as_dict(table.get(request_id)).update(result=result))

    def set_setting(self, key: str, value: Any) -> None:
        """Write a single editable ``platforms.line.<key>`` and persist.

        Raises :class:`WhitelistError` for a key not in the editable allowlist
        (so the endpoint can't be used to write arbitrary config paths).
        ``approval_channels`` is merged: a platform missing from ``value`` keeps its switch (a dropped key
        would otherwise fall back to its default, on).
        """
        if key not in self._EDITABLE_SETTINGS:
            raise WhitelistError(f"setting not editable: {key!r}")
        if key == "approval_channels" and isinstance(value, dict):
            value = {**self._as_dict(self._line_config().get(key)), **value}
        self._write_field(key, value)

    def list(self, scope: Optional[str] = None) -> dict:
        """Return the whitelist plus meta.

        With ``scope`` (dm|group|room) returns only that scope's list under its
        canonical key. Without, returns all three keys. Meta is always attached
        under ``"meta"``.
        """
        wl = self._whitelist()
        result: Dict[str, Any] = {}
        if scope is None:
            for list_key in ("users", "groups", "rooms"):
                result[list_key] = self._as_list(wl.get(list_key))
        else:
            list_key = _SCOPE_TO_LISTKEY.get(scope)
            if list_key is None:
                raise WhitelistError(f"unknown scope: {scope!r}")
            result[list_key] = self._as_list(wl.get(list_key))
        result["meta"] = self._meta()
        return result

    # ------------------------------------------------------------------
    # mutations
    # ------------------------------------------------------------------
    def add(
        self,
        scope: str,
        source_id: str,
        *,
        added_by: str,
        note: str = "",
        name: str = "",
    ) -> None:
        """Add ``source_id`` to ``scope`` (dm->users). Idempotent.

        Records a meta entry and clears any pending unauthorized dedup state
        for this id (a freshly authorized source starts clean).
        """
        list_key = _SCOPE_TO_LISTKEY.get(scope)
        if list_key is None:
            raise WhitelistError(f"unknown scope: {scope!r}")

        wl = self._whitelist()
        current = self._as_list(wl.get(list_key))
        if source_id not in current:
            current.append(source_id)
            wl[list_key] = current
            self._write_field("whitelist", wl)

        # meta entry
        meta = self._meta()
        meta_key = _SCOPE_TO_METAKEY[scope]
        bucket = self._as_dict(meta.get(meta_key))
        entry = self._as_dict(bucket.get(source_id))
        entry.setdefault("added_by", added_by)
        entry.setdefault("added_at", time.time())
        entry["added_at"] = time.time() if entry.get("left_at") else entry["added_at"]
        entry.pop("left_at", None)  # re-approved after the bot had been removed from it
        if name:
            entry["name"] = name
        if note:
            entry["note"] = note
        bucket[source_id] = entry
        meta[meta_key] = bucket
        self._write_field("meta", meta)

        # a newly authorized source should not carry stale reject state
        self.clear_unauthorized(source_id)

    def remove(self, scope: str, source_id: str) -> bool:
        """Remove ``source_id`` from ``scope``.

        Idempotent: returns ``True`` if the id was present (and has now been
        removed + persisted), ``False`` if it was already absent (a no-op — the
        desired end state already holds). Raises :class:`WhitelistError` if the
        scope is unknown or the id is a protected admin (admin no-delete).
        """
        list_key = _SCOPE_TO_LISTKEY.get(scope)
        if list_key is None:
            raise WhitelistError(f"unknown scope: {scope!r}")

        if source_id in self._as_list(self._line_config().get("admins")):
            raise WhitelistError(
                f"cannot remove {source_id!r}: protected admin (no-delete)"
            )

        wl = self._whitelist()
        current = self._as_list(wl.get(list_key))
        if source_id not in current:
            return False
        wl[list_key] = [x for x in current if x != source_id]
        self._write_field("whitelist", wl)
        # A later re-approval must start from "whole chat", not silently revive an old member list.
        if scope in _MEMBER_SCOPES:
            self._update_chat_meta(scope, source_id, lambda e: [e.pop(k, None) for k in ("mode", "members")])
        return True

    # ------------------------------------------------------------------
    # per-chat member mode (groups / rooms)
    # ------------------------------------------------------------------
    # meta.<groups|rooms>[id].mode: "all" (default — every member may talk) | "members" (only the ids in
    # meta.<...>[id].members, plus admins). The mode is explicit so an emptied member list never falls
    # back to "everyone": a "members" chat with no members admits admins only.
    def _chat_meta(self, scope: str, chat_id: str) -> Dict[str, Any]:
        bucket = self._as_dict(self._meta().get(_SCOPE_TO_METAKEY[scope]))
        return self._as_dict(bucket.get(chat_id))

    def _update_chat_meta(self, scope: str, chat_id: str, mutate: Callable[[Dict[str, Any]], Any]) -> None:
        meta = self._meta()
        meta_key = _SCOPE_TO_METAKEY[scope]
        bucket = self._as_dict(meta.get(meta_key))
        entry = self._as_dict(bucket.get(chat_id))
        mutate(entry)
        bucket[chat_id] = entry
        meta[meta_key] = bucket
        self._write_field("meta", meta)

    def set_entry_info(self, scope: str, source_id: str, *, name: Optional[str] = None,
                       note: Optional[str] = None) -> Dict[str, Any]:
        """Edit the display name / note kept for an authorized entry (``None`` leaves a field as is, ``""``
        clears it)."""
        meta_key = _SCOPE_TO_METAKEY.get(scope)
        if meta_key is None:
            raise WhitelistError(f"unknown scope: {scope!r}")
        meta = self._meta()
        bucket = self._as_dict(meta.get(meta_key))
        entry = self._as_dict(bucket.get(source_id))
        for key, value in (("name", name), ("note", note)):
            if value is None:
                continue
            if str(value).strip():
                entry[key] = str(value).strip()
            else:
                entry.pop(key, None)
        bucket[source_id] = entry
        meta[meta_key] = bucket
        self._write_field("meta", meta)
        return entry

    def set_requires_mention(self, scope: str, chat_id: str, value: Optional[bool]) -> None:
        """Per-chat override of the @mention gate; ``None`` drops the override (back to the global
        ``requires_mention``)."""
        if scope not in _MEMBER_SCOPES:
            raise WhitelistError("requires_mention applies to groups and rooms only")
        if value is None:
            self._update_chat_meta(scope, chat_id, lambda e: e.pop("requires_mention", None))
        else:
            self._update_chat_meta(scope, chat_id, lambda e: e.update({"requires_mention": bool(value)}))

    def mention_override(self, scope: str, chat_id: str) -> Optional[bool]:
        entry = self._chat_meta(scope, chat_id) if scope in _MEMBER_SCOPES else {}
        return bool(entry["requires_mention"]) if "requires_mention" in entry else None

    def list_left(self) -> list:
        """Groups/rooms the bot was removed from that are not authorized now, newest departure first.
        Their mode/members are kept, so re-approving restores the earlier setting."""
        rows = []
        for scope in ("group", "room"):
            bucket = self._as_dict(self._meta().get(_SCOPE_TO_METAKEY[scope]))
            for chat_id, raw in bucket.items():
                entry = self._as_dict(raw)
                if not entry.get("left_at") or self.is_allowed(scope, chat_id):
                    continue
                rows.append({
                    "scope": scope, "id": chat_id, "name": entry.get("name", ""),
                    "note": entry.get("note", ""), "left_at": entry.get("left_at"),
                    "added_at": entry.get("added_at"), "mode": self.chat_mode(scope, chat_id),
                    "member_count": len(self.chat_members(scope, chat_id)),
                })
        rows.sort(key=lambda r: r.get("left_at") or 0.0, reverse=True)
        return rows

    def chat_mode(self, scope: str, chat_id: str) -> str:
        """``"members"`` when the chat is restricted to listed members, else ``"all"``."""
        if scope not in _MEMBER_SCOPES:
            return _MODE_ALL
        return _MODE_MEMBERS if self._chat_meta(scope, chat_id).get("mode") == _MODE_MEMBERS else _MODE_ALL

    def chat_members(self, scope: str, chat_id: str) -> list:
        if scope not in _MEMBER_SCOPES:
            return []
        return [str(m) for m in self._as_list(self._chat_meta(scope, chat_id).get("members"))]

    def member_may_talk(self, scope: str, chat_id: str, user_id: Optional[str]) -> bool:
        """Whether ``user_id`` may trigger the agent in an (already authorized) group/room.

        ``"all"`` mode admits everyone, including senders LINE gave no userId. ``"members"`` mode needs a
        real userId that is listed or belongs to an admin — a missing id is never admitted."""
        if self.chat_mode(scope, chat_id) == _MODE_ALL:
            return True
        if not user_id:
            return False
        return user_id in self.chat_members(scope, chat_id) or self.is_card_admin("line", user_id)

    def add_chat_members(
        self, scope: str, chat_id: str, user_ids: list, *, added_by: str = "",
        names: Optional[Dict[str, str]] = None,
    ) -> list:
        """Switch the chat to ``"members"`` mode and add ``user_ids``. Returns the resulting member list.

        ``names`` (userId → display name, e.g. from the @mention text) is kept under ``member_names`` for
        the Dashboard; a blank name never overwrites a known one."""
        if scope not in _MEMBER_SCOPES:
            raise WhitelistError(f"member mode is not available for scope {scope!r}")
        ids = [str(u).strip() for u in (user_ids or []) if str(u).strip()]

        def mutate(entry: Dict[str, Any]) -> None:
            members = [str(m) for m in self._as_list(entry.get("members"))]
            for u in ids:
                if u not in members:
                    members.append(u)
            entry["mode"] = _MODE_MEMBERS
            entry["members"] = members
            known = self._as_dict(entry.get("member_names"))
            known.update({str(k): str(v) for k, v in (names or {}).items() if str(v).strip()})
            if known:
                entry["member_names"] = known
            if added_by:
                entry["members_updated_by"] = added_by
            entry["members_updated_at"] = time.time()

        self._update_chat_meta(scope, chat_id, mutate)
        return self.chat_members(scope, chat_id)

    def remove_chat_members(self, scope: str, chat_id: str, user_ids: list) -> list:
        """Drop ``user_ids`` from the member list (the mode stays as it is). Returns the remaining list."""
        if scope not in _MEMBER_SCOPES:
            raise WhitelistError(f"member mode is not available for scope {scope!r}")
        drop = {str(u) for u in (user_ids or [])}
        self._update_chat_meta(scope, chat_id, lambda e: e.__setitem__(
            "members", [str(m) for m in self._as_list(e.get("members")) if str(m) not in drop]))
        return self.chat_members(scope, chat_id)

    @staticmethod
    def _chat_key(scope: str, chat_id: str) -> str:
        return f"{scope}:{chat_id}"

    def known_members(self, scope: str, chat_id: str) -> Dict[str, Any]:
        """userId → ``{"name", "seen_at"}`` for members the bot has seen join or speak in this chat.

        Kept in the state file (``known_members["<scope>:<chat_id>"]``); until the first write a host still
        reads the legacy ``meta.<bucket>[id].known_members`` copies from config.yaml."""
        if scope not in _MEMBER_SCOPES:
            return {}
        return self._as_dict(self._state_get("known_members").get(self._chat_key(scope, chat_id)))

    def record_known_member(self, scope: str, chat_id: str, user_id: str, *, name: str = "") -> bool:
        """Remember a member's userId (and display name) so the Dashboard can offer them for members-only
        mode before they ever talk to the bot. Writes only when the id is new or its name changed; returns
        whether it wrote. Never changes who may talk."""
        if scope not in _MEMBER_SCOPES or not user_id:
            return False
        current = self._as_dict(self.known_members(scope, chat_id).get(user_id))
        if current and (not name or current.get("name") == name):
            return False
        key = self._chat_key(scope, chat_id)

        def mutate(table: Dict[str, Any]) -> None:
            rows = self._as_dict(table.get(key))
            row = self._as_dict(rows.get(user_id))
            row.setdefault("seen_at", time.time())
            if name:
                row["name"] = name
            rows[user_id] = row
            table[key] = rows

        self._state_update("known_members", mutate)
        return True

    def forget_known_member(self, scope: str, chat_id: str, user_id: str) -> bool:
        """Drop a member who left the chat from ``known_members``."""
        if user_id not in self.known_members(scope, chat_id):
            return False
        key = self._chat_key(scope, chat_id)
        self._state_update("known_members", lambda table: self._as_dict(table.get(key)).pop(user_id, None))
        return True

    def chats_with_member(self, user_id: str) -> list:
        """Whitelisted groups/rooms where ``user_id`` is a listed or known member, as
        ``[{"scope", "id", "name", "listed"}]``. Lets an admin see who a DM applicant is."""
        if not user_id:
            return []
        out = []
        wl = self._whitelist()
        for scope in ("group", "room"):
            for chat_id in self._as_list(wl.get(_SCOPE_TO_LISTKEY[scope])):
                listed = user_id in self.chat_members(scope, chat_id)
                if listed or user_id in self.known_members(scope, chat_id):
                    name = str(self._chat_meta(scope, chat_id).get("name") or "")
                    out.append({"scope": scope, "id": chat_id, "name": name, "listed": listed})
        return out

    def mark_chat_left(self, scope: str, chat_id: str, *, event_time: Optional[float] = None) -> bool:
        """The bot was removed from (or left) a group/room: take it off the store whitelist.

        Returns whether it was listed. What the admins decided about the chat is KEPT — its mode and member
        list stay in meta, so approving a re-invite restores "listed members only" instead of quietly
        reopening it to everyone, and an "ignore" stays in force. ``left_at`` records the departure so the
        approval card can say "this group was authorized before". Seen members are forgotten (they are
        re-learned on the way back).

        ``event_time`` (the webhook's ``timestamp``, seconds) guards against a stale, redelivered ``leave``:
        one older than the chat's latest approval is ignored."""
        if scope not in _MEMBER_SCOPES:
            raise WhitelistError(f"not a group/room scope: {scope!r}")
        meta = self._chat_meta(scope, chat_id)
        if event_time is not None:
            try:
                if float(meta.get("added_at") or 0) > float(event_time):
                    return False
            except (TypeError, ValueError):
                pass
        list_key = _SCOPE_TO_LISTKEY[scope]
        wl = self._whitelist()
        current = self._as_list(wl.get(list_key))
        was_listed = chat_id in current
        if was_listed:
            wl[list_key] = [x for x in current if x != chat_id]
            self._write_field("whitelist", wl)
        if was_listed or meta:
            self._update_chat_meta(scope, chat_id, lambda e: e.update({"left_at": time.time()}))
        if self.known_members(scope, chat_id):
            key = self._chat_key(scope, chat_id)
            self._state_update("known_members", lambda table: table.pop(key, None))
        self.clear_unauthorized(chat_id, keep_ignored=True)
        return was_listed

    def open_chat(self, scope: str, chat_id: str) -> None:
        """Back to ``"all"`` mode. The member list is kept so it can be re-applied later."""
        if scope not in _MEMBER_SCOPES:
            raise WhitelistError(f"member mode is not available for scope {scope!r}")
        self._update_chat_meta(scope, chat_id, lambda e: e.__setitem__("mode", _MODE_ALL))

    # ------------------------------------------------------------------
    # unauthorized dedup / throttle (§2.6)
    # ------------------------------------------------------------------
    def _seen(self) -> Dict[str, Any]:
        return self._state_get("unauthorized_seen")

    def _seen_entry(self, source_id: str) -> Dict[str, Any]:
        return self._as_dict(self._seen().get(source_id))

    def should_notify_unauthorized(
        self, source_id: str, window_sec: Optional[int] = None
    ) -> bool:
        """Whether to notify admins about this unauthorized source.

        Default (``window_sec is None``): notify **once only** — subsequent
        calls return False until :meth:`clear_unauthorized`. With a window,
        re-notify once the window since ``last_notified`` has elapsed.

        An ``ignored`` source is never re-notified regardless of window.
        """
        entry = self._seen_entry(source_id)
        if entry.get("status") == "ignored":
            return False
        last = entry.get("last_notified")
        if last is None:
            return True
        if window_sec is None:
            return False
        try:
            return (time.time() - float(last)) >= float(window_sec)
        except (TypeError, ValueError):
            return True

    def should_reply_unauthorized(
        self, source_id: str, window_sec: int = 86400
    ) -> bool:
        """Whether to send a one-off reply to an unauthorized source.

        Per-source once / ``window_sec`` (default 24h) since ``last_replied``.
        """
        entry = self._seen_entry(source_id)
        last = entry.get("last_replied")
        if last is None:
            return True
        try:
            return (time.time() - float(last)) >= float(window_sec)
        except (TypeError, ValueError):
            return True

    def _mutate_seen(self, source_id: str, updates: Any) -> None:
        """Update one ``unauthorized_seen`` entry inside the state lock. ``updates`` is a dict to merge or a
        callable ``(entry) -> None`` that edits the entry as it is under the lock (for counters)."""
        def mutate(seen: Dict[str, Any]) -> None:
            entry = self._as_dict(seen.get(source_id))
            if callable(updates):
                updates(entry)
            else:
                entry.update(updates)
            seen[source_id] = entry

        self._state_update("unauthorized_seen", mutate)

    def mark_unauthorized_notified(self, source_id: str) -> None:
        now = time.time()

        def bump(entry: Dict[str, Any]) -> None:
            entry.setdefault("first_seen", now)
            entry["last_notified"] = now
            entry["count"] = int(entry.get("count", 0) or 0) + 1

        self._mutate_seen(source_id, bump)

    def mark_unauthorized_replied(self, source_id: str) -> None:
        now = time.time()

        def mark(entry: Dict[str, Any]) -> None:
            entry.setdefault("first_seen", now)
            entry["last_replied"] = now

        self._mutate_seen(source_id, mark)

    def record_attempt(
        self,
        source_id: str,
        *,
        platform: str = "line",
        source_type: str,
        name: str = "",
    ) -> None:
        """Upsert a pending-queue entry for an unauthorized ``source_id``.

        New id -> ``first_seen`` = now, ``status`` = "pending", ``count`` 0->1.
        Every call -> ``last_seen`` = now, ``count`` += 1, refresh
        ``platform``/``source_type``. ``name`` overwrites only when non-empty
        (a resolved name is never blanked). ``last_notified``/``last_replied``
        are left untouched — notify/reply throttling owns those.
        """
        now = time.time()

        def upsert(entry: Dict[str, Any]) -> None:
            entry.setdefault("first_seen", now)
            entry.setdefault("status", "pending")
            entry["last_seen"] = now
            entry["count"] = int(entry.get("count", 0) or 0) + 1
            entry["platform"] = platform
            entry["source_type"] = source_type
            if name:
                entry["name"] = name

        self._mutate_seen(source_id, upsert)

    def record_unauthorized_attempt(self, source_id: str, meta: dict) -> None:
        """Log a DM-stranger attempt (thin delegate to :meth:`record_attempt`).

        Kept for existing callers with the old ``(source_id, meta)`` signature;
        the DM ``name`` (if any) is lifted out of ``meta`` and threaded through
        the single ``record_attempt`` code path. Extra ``meta`` keys are stored
        on the entry so nothing is lost.
        """
        meta = meta if isinstance(meta, dict) else {}
        self.record_attempt(
            source_id, source_type="dm", name=meta.get("name", "")
        )
        # preserve any extra meta keys (note/text/user_id/...) on the entry,
        # without clobbering the fields record_attempt just set.
        extra = {
            k: v
            for k, v in meta.items()
            if k not in {"name", "source_type", "platform"}
        }
        if extra:
            self._mutate_seen(source_id, extra)

    def list_pending(self) -> list:
        """Pending unauthorized sources, newest first.

        Excludes entries marked ``ignored`` and any id that is *currently*
        whitelisted for its scope. Sorted by ``last_seen`` descending. Each
        item is a flat dict with defaulted fields, never raising on gaps.
        """
        seen = self._seen()
        result: list = []
        for source_id, raw in seen.items():
            entry = self._as_dict(raw)
            if entry.get("status") == "ignored":
                continue
            # Infer source_type from the id prefix for legacy entries so the UI
            # shows the right type and the "already whitelisted" filter works.
            source_type = entry.get("source_type", "") or _infer_scope_from_id(source_id)
            if source_type and self.is_allowed(source_type, source_id):
                continue
            last_seen = entry.get("last_seen", entry.get("first_seen", 0.0))
            result.append(
                {
                    "platform": entry.get("platform", "line"),
                    "source_type": source_type,
                    "id": source_id,
                    "name": entry.get("name", ""),
                    "first_seen": entry.get("first_seen", last_seen),
                    "last_seen": last_seen,
                    "count": int(entry.get("count", 0) or 0),
                    "last_notified": entry.get("last_notified"),
                    "last_replied": entry.get("last_replied"),
                    "status": entry.get("status", "pending"),
                }
            )
        result.sort(key=lambda e: e.get("last_seen") or 0.0, reverse=True)
        return result

    def approve_pending(self, source_id: str, *, added_by: str = "") -> dict:
        """Whitelist a pending source, then drop it from the pending queue.

        Resolves ``scope`` from the entry's ``source_type`` (dm/group/room,
        already the store's scope vocabulary), calls :meth:`add` with the
        stored ``name``, then :meth:`clear_unauthorized`. Returns
        ``{"approved": True, "scope", "id"}`` on success, or
        ``{"approved": False, "reason": "not found", "id"}`` if there is no
        entry (or it lacks a usable source_type).
        """
        seen = self._seen()
        if source_id not in seen:
            return {"approved": False, "reason": "not found", "id": source_id}
        entry = self._as_dict(seen.get(source_id))
        scope = entry.get("source_type", "")
        if scope not in _SCOPE_TO_LISTKEY:
            # Legacy entry with no source_type (or a bad one): fall back to the
            # LINE id prefix so it can still be approved (U→dm/C→group/R→room).
            scope = _infer_scope_from_id(source_id)
        if scope not in _SCOPE_TO_LISTKEY:
            return {"approved": False, "reason": "unresolved scope", "id": source_id}
        self.add(
            scope, source_id, added_by=added_by, name=entry.get("name", "")
        )
        # add() already clears unauthorized state, but call it explicitly per
        # contract in case add()'s cleanup ever changes.
        self.clear_unauthorized(source_id)
        return {"approved": True, "scope": scope, "id": source_id}

    def ignore_pending(self, source_id: str) -> bool:
        """Mark a source ``ignored`` so it is suppressed from notify/list.

        Creates a minimal entry if none exists so the decision sticks even for
        a source not yet recorded. Always returns ``True``.
        """
        entry = self._seen_entry(source_id)
        updates: Dict[str, Any] = {"status": "ignored", "ignored_at": time.time()}
        if "first_seen" not in entry:
            updates["first_seen"] = time.time()
        self._mutate_seen(source_id, updates)
        return True

    def list_ignored(self) -> list:
        """Sources an admin chose to ignore, newest first — same row shape as :meth:`list_pending`."""
        rows = []
        for source_id, raw in self._seen().items():
            entry = self._as_dict(raw)
            if entry.get("status") != "ignored":
                continue
            rows.append({
                "platform": entry.get("platform", "line"),
                "source_type": entry.get("source_type", "") or _infer_scope_from_id(source_id),
                "id": source_id,
                "name": entry.get("name", ""),
                "first_seen": entry.get("first_seen"),
                "last_seen": entry.get("last_seen", entry.get("first_seen")),
                "count": int(entry.get("count", 0) or 0),
                "ignored_at": entry.get("ignored_at"),
                "status": "ignored",
            })
        rows.sort(key=lambda e: e.get("ignored_at") or e.get("last_seen") or 0.0, reverse=True)
        return rows

    def unignore(self, source_id: str, *, back_to_pending: bool = False) -> bool:
        """Undo :meth:`ignore_pending`. By default the source is forgotten entirely, so its next message is a
        fresh attempt (it notifies admins again and lands in the pending queue); ``back_to_pending`` instead
        puts it straight back in the pending queue (the Dashboard's "undo" right after an ignore).
        Returns whether it was ignored."""
        if self._seen_entry(source_id).get("status") != "ignored":
            return False
        if back_to_pending:
            def mutate(seen: Dict[str, Any]) -> None:
                entry = self._as_dict(seen.get(source_id))
                entry["status"] = "pending"
                entry.pop("ignored_at", None)
                seen[source_id] = entry

            self._state_update("unauthorized_seen", mutate)
            return True
        self.clear_unauthorized(source_id)
        return True

    def set_name(self, source_id: str, name: str) -> None:
        """Backfill a resolved display ``name`` onto a pending entry.

        No-op for a blank name (never blanks an already-resolved name). Creates
        the entry if absent so a late-resolved name is not lost.
        """
        if not name:
            return
        self._mutate_seen(source_id, {"name": name})

    def clear_unauthorized(self, source_id: str, *, keep_ignored: bool = False) -> None:
        """Forget ``source_id``'s attempt record. ``keep_ignored`` leaves an admin's "ignore" in place."""
        entry = self._seen().get(source_id)
        if entry is None or (keep_ignored and self._as_dict(entry).get("status") == "ignored"):
            return

        def drop(seen: Dict[str, Any]) -> None:
            if keep_ignored and self._as_dict(seen.get(source_id)).get("status") == "ignored":
                return
            seen.pop(source_id, None)

        self._state_update("unauthorized_seen", drop)

    # ------------------------------------------------------------------
    # media retention (§7)
    # ------------------------------------------------------------------
    def retention_days(self, source_id: Optional[str] = None) -> int:
        """Media retention window in days.

        Global default is ``platforms.line.retention_days`` (falling back to
        3). A per-source override may live under ``meta.groups[id]`` or
        ``meta.users[id]`` as ``retention_days``.
        """
        line = self._line_config()
        try:
            default = int(line.get("retention_days", _DEFAULT_RETENTION_DAYS))
        except (TypeError, ValueError):
            default = _DEFAULT_RETENTION_DAYS

        if source_id is None:
            return default

        meta = self._meta()
        for bucket_key in ("groups", "users", "rooms"):
            bucket = self._as_dict(meta.get(bucket_key))
            entry = self._as_dict(bucket.get(source_id))
            if "retention_days" in entry:
                try:
                    return int(entry["retention_days"])
                except (TypeError, ValueError):
                    return default
        return default


# ----------------------------------------------------------------------
# audit log: every authorization change, on every channel, for 7 days
# ----------------------------------------------------------------------
# Confirmed requests already keep their own history in ``authz_requests``; this log covers the changes made
# directly (Dashboard, Telegram panel, the Telegram/Discord approval cards) and the ones LINE events cause
# (the bot is removed from a group, a member leaves). The caller names its channel with
# ``with store.acting("web", actor):``; outside that block a change is recorded as a LINE event ("system").
# Only the outermost audited call is recorded (``approve_pending`` → ``add`` is one entry), and
# ``acting(..., quiet=True)`` (used while applying a confirmed request) records nothing.
_AUDIT_CTX: "contextvars.ContextVar[Optional[Dict[str, Any]]]" = contextvars.ContextVar("line_audit_ctx", default=None)
_AUDIT_DEPTH: "contextvars.ContextVar[int]" = contextvars.ContextVar("line_audit_depth", default=0)
AUDIT_TTL = 7 * 86400
AUDIT_MAX = 2000
_SCOPE_WORD = {"dm": "私訊", "group": "群組", "room": "聊天室"}
_MENTION_WORD = {None: "跟隨全域設定", True: "需要 @", False: "不需 @"}
_SETTING_WORD = {
    "requires_mention": "群組需要 @ 才回應", "observe_unmentioned": "旁聽未 @ 的訊息",
    "allow_all_users": "允許所有人私訊", "retention_days": "媒體保留天數",
    "media_backfill_window_minutes": "媒體回溯時間窗", "unauthorized_notify": "未授權通知對象",
    "media": "媒體類型保留／丟棄",
}
_PLATFORM_WORD = {"line": "LINE", "telegram": "Telegram", "discord": "Discord"}


@contextlib.contextmanager
def _acting(self, channel: str, actor: str = "", *, quiet: bool = False):
    token = _AUDIT_CTX.set({"channel": str(channel or "system"), "actor": str(actor or ""), "quiet": quiet})
    try:
        yield self
    finally:
        _AUDIT_CTX.reset(token)


def _audit_label(self, scope: str, source_id: str) -> str:
    """Display name for an id: the whitelist meta name, else the pending entry's name, else a short id."""
    name = ""
    meta_key = _SCOPE_TO_METAKEY.get(scope)
    if meta_key:
        name = str(self._as_dict(self._as_dict(self._meta().get(meta_key)).get(source_id)).get("name") or "")
    if not name:
        try:
            name = str(self._seen_entry(source_id).get("name") or "")
        except Exception:
            name = ""
    return name or (str(source_id)[:10] + "…")


def _member_word(self, scope: str, chat_id: str, uid: str) -> str:
    meta = self._chat_meta(scope, chat_id)
    name = self._as_dict(meta.get("member_names")).get(uid) or self._as_dict(
        self.known_members(scope, chat_id).get(uid)).get("name")
    return str(name or (uid[:10] + "…"))


def _record_audit(self, text: str, *, scope: str = "", source_id: str = "") -> None:
    ctx = _AUDIT_CTX.get() or {"channel": "system", "actor": ""}
    now = time.time()
    row = {"at": now, "text": text, "channel": ctx["channel"], "actor": ctx["actor"],
           "scope": scope, "id": source_id}

    def mutate(table: Dict[str, Any]) -> None:
        for key in [k for k, v in table.items() if now - float(self._as_dict(v).get("at") or 0) > AUDIT_TTL]:
            table.pop(key, None)
        while len(table) >= AUDIT_MAX:
            table.pop(min(table, key=lambda k: float(self._as_dict(table[k]).get("at") or 0)), None)
        key = f"{now:.6f}"
        while key in table:
            key += "_"
        table[key] = row

    self._state_update("authz_audit", mutate)


def _list_audit(self) -> list:
    """The direct changes and LINE events of the last 7 days, newest first:
    ``[{at, text, channel, actor, scope, id}]`` (confirmed requests are in :meth:`list_requests`)."""
    now = time.time()
    rows = [dict(self._as_dict(v)) for v in self._state_get("authz_audit").values()]
    rows = [r for r in rows if now - float(r.get("at") or 0) <= AUDIT_TTL]
    rows.sort(key=lambda r: float(r.get("at") or 0), reverse=True)
    return rows


def _chat_pre(self, scope, chat_id, *a, **kw):
    return {"scope": scope, "id": chat_id, "label": self._audit_label(scope, chat_id), "mode": self.chat_mode(scope, chat_id)
            if scope in _MEMBER_SCOPES else "", "listed": self.is_allowed(scope, chat_id),
            "left": bool(self._chat_meta(scope, chat_id).get("left_at")) if scope in _MEMBER_SCOPES else False}


def _t_add(self, pre, result, scope, source_id, *a, **kw):
    if pre["listed"]:
        return None
    if pre["left"]:
        return f"重新核准{_SCOPE_WORD.get(scope, '')} {pre['label']}（恢復原本的成員設定）"
    return f"加入{_SCOPE_WORD.get(scope, '')}白名單：{self._audit_label(scope, source_id)}"


def _t_remove(self, pre, result, scope, source_id, *a, **kw):
    return f"取消{_SCOPE_WORD.get(scope, '')}授權：{pre['label']}" if result else None


def _t_open(self, pre, result, scope, chat_id, *a, **kw):
    return None if pre["mode"] == _MODE_ALL else f"{pre['label']} 改為全員可對話"


def _members_pre(self, scope, chat_id, user_ids=None, *a, **kw):
    pre = _chat_pre(self, scope, chat_id)
    pre["members"] = self.chat_members(scope, chat_id)
    pre["names"] = {u: _member_word(self, scope, chat_id, str(u)) for u in (user_ids or [])}
    return pre


def _t_add_members(self, pre, result, scope, chat_id, user_ids=None, *a, **kw):
    added = [u for u in result if u not in pre["members"]]
    who = "、".join(_member_word(self, scope, chat_id, u) for u in added)
    switched = pre["mode"] != _MODE_MEMBERS
    if not added and not switched:
        return None
    parts = (["改為只限指定成員"] if switched else []) + ([f"加入成員 {who}"] if who else [])
    return f"{pre['label']} " + "，".join(parts)


def _t_remove_members(self, pre, result, scope, chat_id, user_ids=None, *a, **kw):
    gone = [u for u in pre["members"] if u not in result]
    if not gone:
        return None
    who = "、".join(pre["names"].get(u) or _member_word(self, scope, chat_id, u) for u in gone)
    tail = "（名單已空，只剩管理員能用）" if not result and pre["mode"] == _MODE_MEMBERS else ""
    return f"{pre['label']} 移除成員 {who}{tail}"


def _t_entry(self, pre, result, scope, source_id, *a, name=None, note=None, **kw):
    parts = [w for w, v in (("名稱", name), ("備註", note)) if v is not None]
    return f"{pre['label']} 更新{'與'.join(parts)}" if parts else None


def _t_mention(self, pre, result, scope, chat_id, value=None, *a, **kw):
    return f"{pre['label']} @ 規則改為「{_MENTION_WORD.get(value if value is None else bool(value))}」"


def _pending_pre(self, source_id, *a, **kw):
    entry = self._seen_entry(source_id)
    scope = entry.get("source_type") or _infer_scope_from_id(source_id)
    pre = _chat_pre(self, scope, source_id) if scope in _SCOPE_TO_METAKEY else {"label": source_id, "left": False}
    pre.update(scope=scope, id=source_id)
    pre["ignored"] = entry.get("status") == "ignored"
    return pre


def _t_approve_pending(self, pre, result, source_id, *a, **kw):
    if not (isinstance(result, dict) and result.get("approved")):
        return None
    tail = "（恢復原本的成員設定）" if pre.get("left") else ""
    return f"核准{_SCOPE_WORD.get(pre.get('scope'), '')} {pre['label']}{tail}"


def _t_ignore(self, pre, result, source_id, *a, **kw):
    return None if pre["ignored"] else f"忽略{_SCOPE_WORD.get(pre.get('scope'), '')} {pre['label']}"


def _t_unignore(self, pre, result, source_id, *a, **kw):
    return f"取消忽略 {pre['label']}" if result else None


def _admins_pre(self, *a, **kw):
    return {"admins": self.admins()}


def _t_admins(self, pre, result, *a, **kw):
    added = [u for u in result if u not in pre["admins"]]
    gone = [u for u in pre["admins"] if u not in result]
    if not added and not gone:
        return None
    label = lambda u: self._audit_label("dm", u)  # noqa: E731
    parts = ([f"新增 {'、'.join(map(label, added))}"] if added else []) + (
        [f"移除 {'、'.join(map(label, gone))}"] if gone else [])
    return "LINE 管理員：" + "，".join(parts)


def _t_card_admins(self, pre, result, platform, ids=None, *a, **kw):
    return f"{_PLATFORM_WORD.get(platform, platform)} 卡片管理員更新為 {len([i for i in ids or [] if str(i).strip()])} 位"


def _setting_pre(self, key, value=None, *a, **kw):
    return {"channels": self.approval_channels()}


def _t_setting(self, pre, result, key, value=None, *a, **kw):
    if key == "approval_channels":
        now = self.approval_channels()
        changes = [f"{_PLATFORM_WORD.get(p, p)} {'開啟' if now[p] else '關閉'}"
                   for p in self.APPROVAL_PLATFORMS if now.get(p) != pre["channels"].get(p)]
        return "可確認授權的平台：" + "、".join(changes) if changes else None
    return f"設定「{_SETTING_WORD.get(key, key)}」改為 {value}"


def _t_left(self, pre, result, scope, chat_id, *a, **kw):
    return f"機器人被移出{_SCOPE_WORD.get(scope, '')} {pre['label']}，已移出白名單（保留原設定）" if result else None


_AUDITED = {
    "add": (_chat_pre, _t_add),
    "remove": (_chat_pre, _t_remove),
    "open_chat": (_chat_pre, _t_open),
    "add_chat_members": (_members_pre, _t_add_members),
    "remove_chat_members": (_members_pre, _t_remove_members),
    "set_entry_info": (_chat_pre, _t_entry),
    "set_requires_mention": (_chat_pre, _t_mention),
    "approve_pending": (_pending_pre, _t_approve_pending),
    "ignore_pending": (_pending_pre, _t_ignore),
    "unignore": (_pending_pre, _t_unignore),
    "set_admins": (_admins_pre, _t_admins),
    "set_card_admins": (lambda self, *a, **kw: {}, _t_card_admins),
    "set_setting": (_setting_pre, _t_setting),
    "mark_chat_left": (_chat_pre, _t_left),
}


def _audited(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    pre_fn, text_fn = _AUDITED[name]

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        depth = _AUDIT_DEPTH.get()
        ctx = _AUDIT_CTX.get() or {}
        record = depth == 0 and not ctx.get("quiet")
        pre = None
        if record:
            try:
                pre = pre_fn(self, *args, **kwargs)
            except Exception:
                logger.debug("audit pre-state for %s failed", name, exc_info=True)
                record = False
        token = _AUDIT_DEPTH.set(depth + 1)
        try:
            result = fn(self, *args, **kwargs)
        finally:
            _AUDIT_DEPTH.reset(token)
        if record:
            try:
                text = text_fn(self, pre, result, *args, **kwargs)
                if text:
                    self._record_audit(text, scope=str(pre.get("scope") or ""), source_id=str(pre.get("id") or ""))
            except Exception:
                logger.warning("audit record for %s failed", name, exc_info=True)
        return result

    return wrapper


WhitelistStore.acting = _acting
WhitelistStore._audit_label = _audit_label
WhitelistStore._record_audit = _record_audit
WhitelistStore.list_audit = _list_audit
for _name in _AUDITED:
    setattr(WhitelistStore, _name, _audited(_name, getattr(WhitelistStore, _name)))
