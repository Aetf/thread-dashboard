import asyncio
import contextlib
import logging
import secrets
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .config import Config
from .model import StateStore
from .sources.ha import HaAuth, HaSource
from .sources.matter import MatterSource
from .sources.mdns import MdnsSource
from .sources.otbr_api import OtbrSource

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

WEB_DIR = Path(__file__).resolve().parent.parent.parent / "web"

cfg = Config()
store = StateStore()
ha_auth = HaAuth(cfg)
otbr = OtbrSource(cfg, store)
matter = MatterSource(cfg, store)
ha = HaSource(cfg, store, ha_auth)
mdns = MdnsSource(cfg, store)

# In-flight OAuth states to reject forged callbacks.
_oauth_states: set[str] = set()

app = FastAPI(title="thread-dashboard")


@app.on_event("startup")
async def startup() -> None:
    for coro in (store.run_notifier(), otbr.run(), matter.run(), ha.run(), mdns.run()):
        asyncio.create_task(coro)


@app.get("/", response_class=HTMLResponse)
async def index():
    return FileResponse(WEB_DIR / "index.html")


@app.get("/api/state")
async def state():
    return store.snapshot()


@app.post("/api/refresh")
async def refresh():
    otbr.refresh_requested.set()
    return {"ok": True}


@app.get("/auth/login")
async def auth_login():
    state_token = secrets.token_urlsafe(16)
    _oauth_states.add(state_token)
    return RedirectResponse(ha_auth.authorize_url(state_token))


@app.get("/auth/callback")
async def auth_callback(code: str = "", state: str = ""):
    # A stale state (container restart, expired login page) just restarts the
    # flow instead of dead-ending on an error page.
    if not code or state not in _oauth_states:
        return RedirectResponse("/auth/login")
    _oauth_states.discard(state)
    await ha_auth.exchange_code(code)
    return RedirectResponse("/")


@app.get("/api/auth/status")
async def auth_status():
    return {"authorized": ha_auth.authorized}


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    await ws.send_json(store.snapshot())
    queue = store.subscribe()
    try:
        while True:
            try:
                snap = await asyncio.wait_for(queue.get(), timeout=25)
            except TimeoutError:
                # Keepalive so idle connections survive reverse-proxy timeouts.
                await ws.send_json({"ping": store.version})
                continue
            await ws.send_json(snap)
    except WebSocketDisconnect:
        pass
    finally:
        store.unsubscribe(queue)


app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


def run() -> None:
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=cfg.port)


if __name__ == "__main__":
    run()
