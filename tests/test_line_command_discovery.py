"""``/line`` is published by REAL plugin discovery of the installed Telegram override (subprocess, throwaway home)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path



_HERE = Path(__file__).resolve().parent          # <repo>/tests/fork_plugins
_REPO = _HERE.parents[1]                          # upstream checkout running the tests
_FORK = _REPO / "fork-plugins"                    # this repo's plugins, as copied for the test run


def test_discovery_publishes_line_command(tmp_path):
    home = tmp_path / "hermes"
    for name in ("telegram", "line"):
        shutil.copytree(_FORK / "platforms" / name, home / "plugins" / "platforms" / name)
    (home / "config.yaml").write_text(
        json.dumps({"plugins": {"enabled": ["platforms/telegram", "platforms/line"]}}), encoding="utf-8")  # JSON is YAML

    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONHOME", "VIRTUAL_ENV")}
    env.update(HERMES_HOME=str(home), HOME=str(tmp_path), USERPROFILE=str(tmp_path), PYTHONPATH=str(_REPO),
               PYTHONIOENCODING="utf-8")
    proc = subprocess.run([sys.executable, "-m", "tests.fork_plugins.line_command_discovery_peer"],
                          cwd=_REPO, env=env, capture_output=True, text=True, encoding="utf-8", timeout=180)
    assert proc.returncode == 0, proc.stderr[-4000:]
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["registered"], (result, proc.stderr[-4000:])
    assert result["handler"] == "_line_command"
    assert result["module"].endswith("telegram.adapter")
