"""Subprocess peer: the real ``PluginManager`` discovers the installed Telegram override and publishes ``/line``.

Run with ``HERMES_HOME`` pointing at a throwaway home whose ``plugins/platforms/telegram`` (and ``.../line``)
are copies of this repo's plugins and whose ``config.yaml`` enables them, exactly like ``install.sh`` +
``hermes plugins enable``. Prints one JSON line with what discovery published.
"""
from __future__ import annotations

import json
import sys


def main() -> None:
    from tests.fork_plugins.test_telegram_platform_whitelist_card import _ensure_telegram_mock
    _ensure_telegram_mock()  # python-telegram-bot is not a test dependency

    from hermes_cli.plugins import PluginManager

    mgr = PluginManager()
    mgr.discover_and_load()
    entry = mgr._plugin_commands.get("line")
    handler = entry["handler"] if entry else None
    print(json.dumps({
        "registered": entry is not None,
        "handler": getattr(handler, "__qualname__", None),
        "module": getattr(handler, "__module__", None),
        "description": entry.get("description") if entry else None,
        "plugins": sorted(p["name"] for p in mgr.list_plugins()),
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
    sys.stdout.flush()
