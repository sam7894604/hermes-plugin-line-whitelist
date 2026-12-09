"""Fresh-interpreter probe: LINE override → real GatewayRunner durable admission → local model stub.

Run by ``test_line_authz_durable.py``. Modeled on upstream's ``tests/gateway/fixtures/native_role_peer.py``:
the real session authority commits every messaging input through ``admit_native``, which re-asks the
connector (``reauthorize_native_roles``) for any input marked ``role_authorized``. Whitelist state lives in
``$HERMES_HOME/config.yaml`` and is read by the real (hot-reloading) ``WhitelistStore``.
"""
import asyncio
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
import traceback

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests" / "gateway" / "fixtures"))

from shared_authority_peer import ModelPeer  # noqa: E402
from tests.waiting import async_wait_until  # noqa: E402


def _write_config(base_url, *, groups, users, group_meta=None):
    line = {"requires_mention": True, "whitelist": {"groups": groups, "users": users}}
    if group_meta:
        line["meta"] = {"groups": group_meta}
    cfg = {
        "model": {"default": "local-wire-stub", "provider": "custom", "base_url": base_url, "context_length": 256000},
        "auxiliary": {"title_generation": {"enabled": False}},
        "terminal": {"cwd": os.environ["HERMES_HOME"]},
        "platforms": {"line": line},
    }
    # JSON is valid YAML; Hermes core ships ruamel, not PyYAML.
    Path(os.environ["HERMES_HOME"], "config.yaml").write_text(json.dumps(cfg, indent=2), encoding="utf-8")


async def probe(peer, base_url):
    from gateway.config import Platform, PlatformConfig
    from gateway.platforms.base import SendResult
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_ingress_context import native_callback
    from persistence.core.errors import AuthorityRefusal
    from tests.fork_plugins._plugin_loader import load_fork_plugin

    line = load_fork_plugin("platforms/line").adapter

    class Adapter(line.LineAdapter):
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            self.deliveries.append((chat_id, content))
            return SendResult(success=True, message_id=f"sent-{len(self.deliveries)}")

        async def send_typing(self, chat_id, metadata=None):
            pass

        async def get_chat_info(self, chat_id):
            return {"name": chat_id, "type": "group"}

    runner = GatewayRunner()
    authority = await initialize_session_authority(runner, profile_id="default", instance_id="line-peer")
    adapter = Adapter(PlatformConfig(enabled=True, extra={"channel_access_token": "tok", "channel_secret": "sec"}))
    adapter.deliveries = []
    adapter._bot_user_id = "Ubot"
    adapter._client = None
    adapter.gateway_runner = runner
    runner.adapters[Platform("line")] = adapter
    runner._wire_adapter_handlers(adapter)

    def group(identity, group_id="Cstore", user_id="Ufriend"):
        return {"type": "message", "replyToken": f"rt-{identity}", "webhookEventId": identity,
                "source": {"type": "group", "groupId": group_id, "userId": user_id},
                "message": {"type": "text", "id": identity, "text": f"@bot LINE_INPUT_{identity}",
                            "mention": {"mentionees": [{"isSelf": True}]}}}

    def dm(identity, user_id="Ufriend"):
        return {"type": "message", "replyToken": f"rt-{identity}", "webhookEventId": identity,
                "source": {"type": "user", "userId": user_id},
                "message": {"type": "text", "id": identity, "text": f"LINE_INPUT_{identity}"}}

    async def send(raw):
        await adapter._dispatch_event(raw)
        await async_wait_until(lambda: not adapter._active_sessions, timeout=60, what="adapter sessions idle")

    results = {}
    # 1. A member nobody listed, in a group whitelisted only in the store, reaches the model.
    await send(group("store-group"))
    results["store_group"] = len(peer.requests)
    assert results["store_group"] == 1, (peer.requests, adapter.deliveries)

    # 2. A store-approved DM user reaches the model (same root cause as the group case).
    await send(dm("store-dm"))
    results["store_dm"] = len(peer.requests)
    assert results["store_dm"] == 2, (peer.requests, adapter.deliveries)

    from gateway.platforms.event import MessageEvent

    async def forged_admission(identity, user_id):
        """A role-marked input that skips the adapter's intake gate: only the durable re-check decides."""
        forged = MessageEvent(text=f"LINE_INPUT_{identity}", message_id=identity, source=adapter.build_source(
            chat_id="Cstore", chat_type="group", user_id=user_id, role_authorized=True))
        with native_callback(runner, forged, Path(os.environ["HERMES_HOME"]), None):
            try:
                await authority.admit_native(forged)
            except AuthorityRefusal as exc:
                return exc.reason
        return "admitted"

    # 3. Members-only group: a non-member's role-marked input is refused at the durable commit, while a
    #    listed member is still admitted through intake.
    _write_config(base_url, groups=["Cstore"], users=["Ufriend"],
                  group_meta={"Cstore": {"mode": "members", "members": ["Ufriend"]}})
    results["non_member"] = await forged_admission("non-member", "Ustranger")
    assert results["non_member"] == "permission_denied", results
    await send(group("listed-member"))
    assert len(peer.requests) == 3, (peer.requests, adapter.deliveries)
    await send(group("stranger-at-intake", user_id="Ustranger"))
    assert len(peer.requests) == 3, peer.requests

    # 4. The flag never supplies permission: once the group is removed from the store, a role-marked
    #    input is refused at the durable commit even though it bypasses the adapter's intake gate.
    _write_config(base_url, groups=[], users=["Ufriend"])
    results["revoked"] = await forged_admission("revoked", "Ufriend")
    assert results["revoked"] == "permission_denied", results
    assert len(peer.requests) == 3

    # 5. And the removed group's members are dropped at intake.
    await send(group("after-removal"))
    assert len(peer.requests) == 3, peer.requests
    print(json.dumps(results), flush=True)


if __name__ == "__main__":
    peer = ThreadingHTTPServer(("127.0.0.1", 0), ModelPeer)
    peer.requests, peer.metadata_requests = [], []
    peer.blocked, peer.release = threading.Event(), threading.Event()
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{peer.server_port}/v1"
    # A user allowlist exists, so without the adapter's grant the gateway re-checks every sender.
    os.environ.update(OPENAI_API_KEY="explicit-loopback-fixture", OPENAI_BASE_URL=base_url,
                      LINE_ALLOWED_USERS="Uadmin")
    _write_config(base_url, groups=["Cstore"], users=["Ufriend"])
    status = 0
    try:
        asyncio.run(probe(peer, base_url))
    except BaseException:
        traceback.print_exc()
        status = 1
    finally:
        peer.shutdown()
        peer.server_close()
    os._exit(status)
