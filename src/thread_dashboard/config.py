import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Config:
    otbr_base: str = os.environ.get("OTBR_BASE", "http://rpi.iot.home.arpa:8081")
    matter_ws: str = os.environ.get("MATTER_WS", "ws://homeassistant.local:5580/ws")
    # HA URL the aggregator talks to (LAN); the public URL is what the user's
    # browser is redirected to for the OAuth login page.
    ha_url: str = os.environ.get("HA_URL", "http://homeassistant.local:8123")
    ha_public_url: str = os.environ.get("HA_PUBLIC_URL", "https://haos.unlimited-code.works")
    # Base URL of this dashboard as seen by the browser; doubles as the HA
    # OAuth client_id, so it must match where /auth/callback is served.
    base_url: str = os.environ.get("BASE_URL", "http://localhost:8480")
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("DATA_DIR", "./data")))
    port: int = int(os.environ.get("PORT", "8480"))

    # Poll cadences (seconds)
    node_poll_interval: float = 15.0
    discovery_interval: float = 300.0
    diag_round_interval: float = 90.0
    ha_states_interval: float = 30.0
    ha_registry_interval: float = 300.0
