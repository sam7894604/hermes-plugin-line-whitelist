"""Store-whitelisted LINE groups and DM users survive the gateway's durable admission.

Runs ``line_authz_peer.py`` in a fresh interpreter (as upstream's role-reauthorization test does) so the
real GatewayRunner, session authority and config-backed whitelist are exercised without the in-process
test doubles of the gateway suite.
"""
import os
from pathlib import Path
import subprocess
import sys


def test_store_whitelist_reaches_model_and_revocation_is_rechecked(tmp_path):
    repo = Path(__file__).resolve().parents[2]
    home, state = tmp_path / "home", tmp_path / "state"
    home.mkdir()
    state.mkdir()
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "LANG", "TZ") if key in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), HERMES_HOME=str(state), PYTHONPATH=str(repo),
               PYTHONIOENCODING="utf-8")
    result = subprocess.run([sys.executable, str(Path(__file__).parent / "line_authz_peer.py")], cwd=tmp_path,
                            env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=240,
                            check=False)
    assert result.returncode == 0, result.stdout + result.stderr
