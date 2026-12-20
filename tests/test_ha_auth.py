import asyncio
import json
from contextlib import asynccontextmanager

from aiohttp import web
import pytest

from thread_dashboard.config import Config
from thread_dashboard.model import StateStore
from thread_dashboard.sources.ha import HaAuth, HaSource


@asynccontextmanager
async def fake_ha(token_handler, ws_handler=None):
    app = web.Application()
    app.router.add_post("/auth/token", token_handler)
    if ws_handler is not None:
        app.router.add_get("/api/websocket", ws_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()


def test_startup_discards_token_with_mismatched_client_id(tmp_path):
    token_file = tmp_path / "ha_token.json"
    token_file.write_text(json.dumps({
        "refresh_token": "old-refresh",
        "access_token": "old-access",
        "client_id": "https://thread.lan.ucw.phd/",
    }))

    cfg = Config(base_url="https://thread.unlimited-code.works", data_dir=tmp_path)
    auth = HaAuth(cfg)

    assert not auth.authorized
    assert not auth.authorized_event.is_set()
    assert not token_file.exists()


async def test_legacy_token_without_client_id_is_kept_and_stamped_on_refresh(tmp_path):
    token_file = tmp_path / "ha_token.json"
    token_file.write_text(json.dumps({"refresh_token": "valid-refresh"}))

    async def handle_token(req: web.Request) -> web.Response:
        form = await req.post()
        assert form["grant_type"] == "refresh_token"
        assert form["refresh_token"] == "valid-refresh"
        assert form["client_id"] == "https://thread.unlimited-code.works/"
        return web.json_response({"access_token": "fresh-access", "expires_in": 1800})

    async with fake_ha(handle_token) as ha_url:
        cfg = Config(
            ha_url=ha_url,
            base_url="https://thread.unlimited-code.works",
            data_dir=tmp_path,
        )
        auth = HaAuth(cfg)
        assert auth.authorized

        token = await auth.access_token()
        assert token == "fresh-access"
        saved = json.loads(token_file.read_text())
        assert saved["client_id"] == "https://thread.unlimited-code.works/"
        assert saved["refresh_token"] == "valid-refresh"


async def test_rejected_refresh_token_clears_credentials_and_stops_polling(tmp_path):
    token_file = tmp_path / "ha_token.json"
    token_file.write_text(json.dumps({"refresh_token": "stale-refresh"}))
    calls = 0

    async def handle_token(req: web.Request) -> web.Response:
        nonlocal calls
        calls += 1
        form = await req.post()
        if form["grant_type"] == "refresh_token":
            return web.json_response({"error": "invalid_request"}, status=400)
        return web.json_response({
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 1800,
        })

    ws_authed = asyncio.Event()

    async def handle_ws(req: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        await ws.send_json({"type": "auth_required"})
        msg = await ws.receive_json()
        if msg.get("access_token") == "new-access":
            await ws.send_json({"type": "auth_ok"})
            ws_authed.set()
            # Keep open until cancelled by the test.
            async for _ in ws:
                pass
        else:
            await ws.send_json({"type": "auth_invalid"})
        return ws

    async with fake_ha(handle_token, handle_ws) as ha_url:
        cfg = Config(
            ha_url=ha_url,
            base_url="https://thread.unlimited-code.works",
            data_dir=tmp_path,
        )
        store = StateStore()
        auth = HaAuth(cfg)
        source = HaSource(cfg, store, auth)

        task = asyncio.create_task(source.run())
        try:
            # Wait briefly: HaSource should hit /auth/token once, clear credentials,
            # publish an "authorize..." status (so the frontend renders the login link),
            # and block waiting for re-authorization without further requests.
            for _ in range(50):
                if not auth.authorized and "ha" in store.sources:
                    break
                await asyncio.sleep(0.02)

            assert calls == 1
            assert not auth.authorized
            assert not token_file.exists()
            assert store.sources["ha"]["ok"] is False
            assert "authorize" in store.sources["ha"]["detail"]

            await asyncio.sleep(0.1)
            assert calls == 1  # No retry spam while unauthorized.

            # Completing OAuth login wakes HaSource immediately without waiting 10-15s.
            await auth.exchange_code("one-time-code")
            await asyncio.wait_for(ws_authed.wait(), timeout=2.0)
            assert auth.authorized
            assert calls == 2
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


async def test_transient_5xx_preserves_refresh_token(tmp_path):
    token_file = tmp_path / "ha_token.json"
    token_file.write_text(json.dumps({"refresh_token": "good-refresh"}))

    async def handle_token(_req: web.Request) -> web.Response:
        return web.Response(text="Bad Gateway", status=502)

    async with fake_ha(handle_token) as ha_url:
        cfg = Config(
            ha_url=ha_url,
            base_url="https://thread.unlimited-code.works",
            data_dir=tmp_path,
        )
        auth = HaAuth(cfg)
        with pytest.raises(RuntimeError, match="502"):
            await auth.access_token()

        # 5xx is transient (e.g. HA restarting); stored credentials must stay intact.
        assert auth.authorized
        assert token_file.exists()


async def test_ws_auth_invalid_forces_token_refresh_on_next_attempt(tmp_path):
    token_file = tmp_path / "ha_token.json"
    token_file.write_text(json.dumps({"refresh_token": "revoked-refresh"}))
    refresh_calls = 0

    async def handle_token(_req: web.Request) -> web.Response:
        nonlocal refresh_calls
        refresh_calls += 1
        if refresh_calls == 1:
            return web.json_response({"access_token": "soon-revoked", "expires_in": 1800})
        return web.json_response({"error": "invalid_grant"}, status=400)

    async def handle_ws(req: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        await ws.send_json({"type": "auth_required"})
        await ws.receive_json()
        await ws.send_json({"type": "auth_invalid", "message": "Invalid access token"})
        return ws

    async with fake_ha(handle_token, handle_ws) as ha_url:
        cfg = Config(
            ha_url=ha_url,
            base_url="https://thread.unlimited-code.works",
            data_dir=tmp_path,
        )
        store = StateStore()
        auth = HaAuth(cfg)
        source = HaSource(cfg, store, auth)

        # First attempt fetches an access token (valid for 1800s), then WS rejects it.
        with pytest.raises(RuntimeError, match="HA auth failed"):
            await source._connect_and_poll()
        assert refresh_calls == 1

        # Next attempt must not reuse the cached access_token for 29 minutes:
        # it refreshes immediately, sees 400 invalid_grant, and clears credentials.
        with pytest.raises(RuntimeError, match="400"):
            await source._connect_and_poll()
        assert refresh_calls == 2
        assert not auth.authorized
        assert not token_file.exists()
