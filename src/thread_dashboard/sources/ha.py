"""Home Assistant source: native OAuth2 flow + WebSocket API client.

Auth follows HA's own OAuth2 authorization-code flow (same mechanism the hab
CLI uses): this dashboard's base URL acts as client_id, the user logs in once
in the browser, and we persist the refresh token to keep access tokens fresh.
"""

import asyncio
import json
import logging
import time
from typing import Any

import aiohttp

from ..config import Config
from ..model import StateStore

log = logging.getLogger(__name__)


def _norm(name: str) -> str:
    return "".join(c for c in name.lower() if c.isalnum())


class HaAuth:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.token_file = cfg.data_dir / "ha_token.json"
        self._tokens: dict[str, Any] = {}
        self._expires_at = 0.0
        self.authorized_event = asyncio.Event()
        if self.token_file.exists():
            try:
                tokens = json.loads(self.token_file.read_text())
                if not isinstance(tokens, dict):
                    raise ValueError("token file root must be a JSON object")
            except ValueError:
                log.warning("corrupt token file ignored")
            else:
                stored_cid = tokens.get("client_id")
                if stored_cid and stored_cid != self.client_id:
                    log.warning(
                        "stored HA token client_id %s != %s; discarding stale token",
                        stored_cid,
                        self.client_id,
                    )
                    self.token_file.unlink(missing_ok=True)
                else:
                    self._tokens = tokens
                    if self.authorized:
                        self.authorized_event.set()

    @property
    def client_id(self) -> str:
        # HA requires the client_id to be a URL; convention is trailing slash.
        return self.cfg.base_url.rstrip("/") + "/"

    @property
    def redirect_uri(self) -> str:
        return self.cfg.base_url.rstrip("/") + "/auth/callback"

    @property
    def authorized(self) -> bool:
        return bool(self._tokens.get("refresh_token"))

    def clear(self) -> None:
        self._tokens = {}
        self._expires_at = 0.0
        self.authorized_event.clear()
        self.token_file.unlink(missing_ok=True)

    def invalidate_access_token(self) -> None:
        self._expires_at = 0.0

    def authorize_url(self, state: str) -> str:
        from urllib.parse import urlencode

        q = urlencode({
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "state": state,
        })
        return f"{self.cfg.ha_public_url}/auth/authorize?{q}"

    async def exchange_code(self, code: str) -> None:
        await self._token_request({
            "grant_type": "authorization_code",
            "code": code,
            "client_id": self.client_id,
        })

    async def access_token(self) -> str:
        if not self.authorized:
            raise RuntimeError("HA not authorized yet")
        if time.time() > self._expires_at - 60:
            await self._token_request({
                "grant_type": "refresh_token",
                "refresh_token": self._tokens["refresh_token"],
                "client_id": self.client_id,
            })
        return self._tokens["access_token"]

    async def _token_request(self, form: dict[str, str]) -> None:
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(f"{self.cfg.ha_url}/auth/token", data=form) as resp:
                raw = await resp.text()
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = raw
                if resp.status != 200:
                    if form.get("grant_type") == "refresh_token" and resp.status in (400, 401):
                        log.warning(
                            "HA rejected refresh token (%s %s); clearing stored credentials",
                            resp.status,
                            body,
                        )
                        self.clear()
                    raise RuntimeError(f"HA token request failed: {resp.status} {body}")
                if not isinstance(body, dict) or "access_token" not in body:
                    raise RuntimeError(f"HA token response malformed: {body}")
        # Refresh responses omit the refresh token; keep the stored one.
        base = {} if form.get("grant_type") == "authorization_code" else self._tokens
        merged = {**base, **body, "client_id": self.client_id}
        self._tokens = merged
        self._expires_at = time.time() + body.get("expires_in", 1800)
        if self.authorized:
            self.authorized_event.set()
        else:
            self.authorized_event.clear()
        self.cfg.data_dir.mkdir(parents=True, exist_ok=True)
        self.token_file.write_text(json.dumps(merged))
        self.token_file.chmod(0o600)


class HaSource:
    def __init__(self, cfg: Config, store: StateStore, auth: HaAuth) -> None:
        self.cfg = cfg
        self.store = store
        self.auth = auth
        self._msg_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        # ext addr -> ha device id, built from matter/node_diagnostics
        self._device_by_ext: dict[str, str] = {}
        self._device_meta: dict[str, dict] = {}
        # normalized device name -> device id, for homekit_controller devices
        # (linked to mesh nodes via the mDNS-discovered accessory name).
        self._homekit_by_name: dict[str, str] = {}
        # (joined identifier string, device id) — matched against the mDNS TXT
        # pairing id, which survives renames.
        self._homekit_ids: list[tuple[str, str]] = []

    async def run(self) -> None:
        auth_detail = "authorize via the dashboard page"
        while True:
            if not self.auth.authorized:
                self.store.source_status("ha", False, auth_detail)
                await self.auth.authorized_event.wait()
                auth_detail = "authorize via the dashboard page"
                continue
            try:
                await self._connect_and_poll()
            except Exception as e:
                log.warning("ha ws disconnected: %s", e)
                if not self.auth.authorized:
                    auth_detail = f"authorize via the dashboard page ({e})"
                    self.store.source_status("ha", False, auth_detail)
                    continue
                self.store.source_status("ha", False, str(e))
            await asyncio.sleep(10)

    async def _connect_and_poll(self) -> None:
        token = await self.auth.access_token()
        ws_url = self.cfg.ha_url.replace("http", "ws", 1) + "/api/websocket"
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(ws_url, heartbeat=30) as ws:
                self._ws = ws
                await ws.receive_json()  # auth_required
                await ws.send_json({"type": "auth", "access_token": token})
                reply = await ws.receive_json()
                if reply.get("type") != "auth_ok":
                    self.auth.invalidate_access_token()
                    raise RuntimeError(f"HA auth failed: {reply}")
                self.store.source_status("ha", True)

                reader = asyncio.create_task(self._read_loop(ws))
                try:
                    await self._poll_loop()
                finally:
                    reader.cancel()

    async def _read_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        async for msg in ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                break
            data = msg.json()
            fut = self._pending.pop(data.get("id"), None)
            if fut and not fut.done():
                if data.get("type") == "result" and not data.get("success", True):
                    fut.set_exception(RuntimeError(str(data.get("error"))))
                else:
                    fut.set_result(data.get("result"))
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ConnectionError("ha ws closed"))
        self._pending.clear()

    async def _cmd(self, type_: str, **kw: Any) -> Any:
        assert self._ws is not None
        self._msg_id += 1
        mid = self._msg_id
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[mid] = fut
        await self._ws.send_json({"id": mid, "type": type_, **kw})
        return await asyncio.wait_for(fut, 15)

    async def _poll_loop(self) -> None:
        last_registry = 0.0
        while True:
            now = asyncio.get_event_loop().time()
            if now - last_registry >= self.cfg.ha_registry_interval or not self._device_by_ext:
                await self._refresh_registries()
                last_registry = asyncio.get_event_loop().time()
            await self._refresh_states()
            await asyncio.sleep(self.cfg.ha_states_interval)

    async def _refresh_registries(self) -> None:
        devices = await self._cmd("config/device_registry/list")
        entities = await self._cmd("config/entity_registry/list")
        areas = await self._cmd("config/area_registry/list")
        area_names = {a["area_id"]: a["name"] for a in areas}

        entities_by_device: dict[str, list[dict]] = {}
        for e in entities:
            if e.get("device_id") and not e.get("disabled_by"):
                entities_by_device.setdefault(e["device_id"], []).append(e)

        self._device_by_ext.clear()
        self._device_meta.clear()
        self._homekit_by_name.clear()
        self._homekit_ids.clear()
        for dev in devices:
            domains = {str(i[0]) for i in dev.get("identifiers", []) if i}
            meta = {
                "deviceId": dev["id"],
                "name": dev.get("name_by_user") or dev.get("name"),
                "area": area_names.get(dev.get("area_id")),
                "manufacturer": dev.get("manufacturer"),
                "model": dev.get("model"),
                "via": dev.get("via_device_id"),
                "entities": [e["entity_id"] for e in entities_by_device.get(dev["id"], [])],
            }
            self._device_meta[dev["id"]] = meta
            if "matter" in domains:
                ext = await self._matter_mac(dev["id"])
                if ext:
                    self._device_by_ext[ext] = dev["id"]
            # homekit_controller uses namespaced identifier domains like
            # "homekit_controller:accessory-id" with values
            # "<pairing-id>:aid:<n>" — the pairing id equals the mDNS TXT id.
            if any(dom.startswith("homekit_controller") for dom in domains):
                if meta["name"]:
                    self._homekit_by_name[_norm(meta["name"])] = dev["id"]
                if dev.get("name") and dev.get("name_by_user"):
                    # The accessory's original name is what mDNS advertises.
                    self._homekit_by_name[_norm(dev["name"])] = dev["id"]
                idstr = " ".join(str(i[1]) for i in dev.get("identifiers", []) if len(i) > 1).lower()
                self._homekit_ids.append((idstr, dev["id"]))

        try:
            datasets = await self._cmd("thread/list_datasets")
            self.store.set_summary(threadDatasets=datasets.get("datasets", []))
        except Exception as e:
            log.debug("thread/list_datasets unavailable: %s", e)

    async def _matter_mac(self, device_id: str) -> str | None:
        try:
            diag = await self._cmd("matter/node_diagnostics", device_id=device_id)
        except Exception:
            return None
        mac = (diag or {}).get("mac_address")
        if mac:
            return mac.replace(":", "").lower()
        return None

    def _link_homekit_nodes(self) -> None:
        for ext, node in self.store.nodes.items():
            if ext in self._device_by_ext:
                continue
            mdns = node.get("mdns") or {}
            device_id = None
            pairing_id = mdns.get("pairingId")
            if pairing_id:
                device_id = next(
                    (did for idstr, did in self._homekit_ids if pairing_id in idstr), None
                )
            if device_id is None and mdns.get("name"):
                device_id = self._homekit_by_name.get(_norm(mdns["name"]))
            if device_id:
                self._device_by_ext[ext] = device_id

    async def _refresh_states(self) -> None:
        self._link_homekit_nodes()
        states = await self._cmd("get_states")
        by_entity = {s["entity_id"]: s for s in states}

        for ext, device_id in self._device_by_ext.items():
            meta = self._device_meta.get(device_id, {})
            ent_states = []
            available = False
            for eid in meta.get("entities", []):
                st = by_entity.get(eid)
                if not st:
                    continue
                if st["state"] != "unavailable":
                    available = True
                ent_states.append({
                    "entityId": eid,
                    "state": st["state"],
                    "name": st.get("attributes", {}).get("friendly_name"),
                    "unit": st.get("attributes", {}).get("unit_of_measurement"),
                })
            self.store.set_node_section(ext, "ha", {
                **{k: meta.get(k) for k in ("name", "area", "manufacturer", "model")},
                "available": available,
                "entities": ent_states[:30],
            })
        self.store.source_status("ha", True)
