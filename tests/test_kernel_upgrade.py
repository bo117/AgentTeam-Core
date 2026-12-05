import asyncio
import socket
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from wda import enterprise
from wda.adapters.local_ws import LocalWSAdapter
from wda.bus import MessageBus
from wda.config import AppConfig
from wda.security import SecurityGate
from wda.webapp import MiniApp, _serve_web_static


def test_shell_assets_survive_kernel_upgrade():
    root = Path(__file__).resolve().parents[1]
    assets = list((root / "ui" / "dist" / "assets").glob("*.js"))
    assert assets
    for asset in assets:
        assert _serve_web_static("/assets/" + asset.name) is not None
    blocked = _serve_web_static("/../../配置/配置示例.yaml")
    assert blocked is None or blocked.status == 403


def test_media_config_and_confirmation_survive_upgrade():
    """这一版去掉了出海赛道，但「不可逆动作要确认」这条不能被一起删掉。"""
    config = AppConfig()
    assert config.volcengine.api_key_env == "VOLCENGINE_ARK_API_KEY"
    assert not hasattr(config, "overseas"), "出海配置应当已经移除"
    assert not hasattr(config, "platforms"), "平台账号配置应当已经移除"
    for mode in ("full", "smart", "strict"):
        config.security.mode = mode
        with patch("wda.security.get_config", return_value=config):
            gate = SecurityGate()
        assert "overwrite_file" in gate._confirm_set


def test_insecure_worker_request_never_dispatches():
    async def scenario():
        app = MiniApp()
        transport = httpx.ASGITransport(app=app, client=("192.0.2.1", 1234))
        with patch.object(enterprise, "enabled", return_value=False), patch(
            "wda.webapp._agentbus_call", new_callable=AsyncMock
        ) as dispatch:
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                response = await client.post(
                    "/api/agentbus/poll", headers={"Authorization": "Bearer abt_test"}, json={}
                )
            assert response.status_code == 403
            dispatch.assert_not_awaited()
    asyncio.run(scenario())


def test_integrated_http_routes():
    async def scenario():
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        config = AppConfig()
        config.web.port = port
        adapter = LocalWSAdapter(MessageBus(), config)
        try:
            await adapter.start()
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                response = await client.get("/")
                assert response.status_code == 200
                assert "no-store" in response.headers["cache-control"]
                root = Path(__file__).resolve().parents[1]
                assert response.content == (root / "ui" / "dist" / "index.html").read_bytes()
                for route in ("/health", "/ready", "/console", "/api/groups", "/api/mcp", "/api/library/index", "/docs"):
                    result = await client.get(route)
                    assert result.status_code == 200, (route, result.text)
                    assert result.headers.get("x-request-id")
                presets = await client.post("/api/bot", json={"endpoint": "engine-presets-list", "payload": {}})
                assert presets.json()["ok"] is True
        finally:
            await adapter.stop()
    asyncio.run(scenario())
