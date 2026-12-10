"""Re-read the LINE ``.env`` allowlists without a restart.

``LINE_ALLOWED_USERS`` / ``_GROUPS`` / ``_ROOMS`` and ``LINE_ALLOW_ALL_USERS`` are loaded into the process
environment once, when the gateway or the dashboard starts, so an edit to ``$HERMES_HOME/.env`` used to need a
restart before either noticed it. :func:`sync` re-reads just those four keys whenever the file changes
(``mtime_ns`` + size) and writes them into ``os.environ``; :data:`generation` goes up each time, so a holder of
a derived snapshot (the LINE adapter's ``allowed_*`` sets) can tell it is stale.

A key that was never in the file (set by systemd or the shell instead) is left alone: only keys this module
has seen in the file are removed from the environment when they disappear from it.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Dict, Optional, Tuple

KEYS = ("LINE_ALLOWED_USERS", "LINE_ALLOWED_GROUPS", "LINE_ALLOWED_ROOMS", "LINE_ALLOW_ALL_USERS")

generation = 0
_sig: Optional[Tuple[int, int]] = None
_seen_in_file: set = set()
_lock = threading.Lock()


def env_path() -> Path:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home()) / ".env"
    except Exception:
        return Path(os.getenv("HERMES_HOME") or Path.home() / ".hermes") / ".env"


def _parse(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, val = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        if sep and key in KEYS:
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1]
            out[key] = val
    return out


def sync(path: Optional[Path] = None) -> bool:
    """Apply the file's LINE allowlist keys to ``os.environ`` if the file changed. Returns True on a change."""
    global generation, _sig
    path = path or env_path()
    try:
        st = path.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return False
    with _lock:
        if sig == _sig:
            return False
        try:
            values = _parse(path.read_text(encoding="utf-8"))
        except OSError:
            return False
        _sig = sig
        changed = False
        for key in KEYS:
            if key in values:
                _seen_in_file.add(key)
                if os.environ.get(key) != values[key]:
                    os.environ[key] = values[key]
                    changed = True
            elif key in _seen_in_file and key in os.environ:
                del os.environ[key]
                changed = True
        if changed:
            generation += 1
        return changed
