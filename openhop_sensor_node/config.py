"""Plugin configuration loading.

Precedence: environment variables (uppercased key) override values in
``$OPENHOP_PLUGIN_DATA/config.json``, which override built-in defaults. The
plugin manager seeds ``config.json`` from the shipped ``config.default.json`` on
install (see docs/plugins.md, "Plugin configuration").
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .cayenne_lpp import CayenneLPPError, encode_item

DEFAULTS: dict[str, Any] = {
    "node_name": "openhop-sensor",
    # Optional fixed sensor identity (hex seed). Empty = generate + persist under
    # $OPENHOP_PLUGIN_DATA/sensor_identity.hex.
    "identity_key": "",
    "latitude": 0.0,
    "longitude": 0.0,
    "battery_voltage": 4.1,
    "telemetry_permissions": 7,
    "poll_interval_seconds": 10.0,
    "advert_interval_seconds": 3600.0,
    "transport": {"mode": "none", "companion_host": "127.0.0.1", "companion_port": 5001},
    "items": [],
    "log_level": "INFO",
}


class ConfigError(ValueError):
    """Raised when configuration is invalid."""


@dataclass
class Settings:
    node_name: str
    identity_key: str
    latitude: float
    longitude: float
    battery_voltage: float
    telemetry_permissions: int
    poll_interval_seconds: float
    advert_interval_seconds: float
    transport: dict[str, Any]
    items: list[dict[str, Any]]
    log_level: str

    @classmethod
    def load(cls, config: dict[str, Any] | None = None) -> Settings:
        raw = dict(DEFAULTS)
        raw.update(_load_config_file() if config is None else config)
        _apply_env_overrides(raw)
        try:
            settings = cls(
                node_name=str(raw["node_name"]).strip() or DEFAULTS["node_name"],
                identity_key=str(raw.get("identity_key", "") or "").strip(),
                latitude=float(raw["latitude"]),
                longitude=float(raw["longitude"]),
                battery_voltage=float(raw["battery_voltage"]),
                telemetry_permissions=int(raw["telemetry_permissions"]),
                poll_interval_seconds=float(raw["poll_interval_seconds"]),
                advert_interval_seconds=float(raw["advert_interval_seconds"]),
                transport=dict(raw["transport"]),
                items=list(raw["items"]),
                log_level=str(raw["log_level"]).upper(),
            )
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"invalid configuration: {exc}") from exc
        _validate(settings)
        return settings


def _load_config_file() -> dict[str, Any]:
    data_dir = os.getenv("OPENHOP_PLUGIN_DATA", "").strip()
    if not data_dir:
        return {}
    path = Path(data_dir) / "config.json"
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"could not read {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ConfigError(f"{path} must contain a JSON object")
    return value


def _apply_env_overrides(raw: dict[str, Any]) -> None:
    scalar_keys = {
        "node_name": str,
        "latitude": float,
        "longitude": float,
        "battery_voltage": float,
        "telemetry_permissions": int,
        "poll_interval_seconds": float,
        "advert_interval_seconds": float,
        "log_level": str,
    }
    for key, caster in scalar_keys.items():
        env = os.getenv(key.upper())
        if env is not None and env != "":
            try:
                raw[key] = caster(env)
            except ValueError as exc:
                raise ConfigError(f"env {key.upper()} must be {caster.__name__}") from exc


def _validate(settings: Settings) -> None:
    if settings.poll_interval_seconds <= 0:
        raise ConfigError("poll_interval_seconds must be > 0")
    if settings.advert_interval_seconds <= 0:
        raise ConfigError("advert_interval_seconds must be > 0")
    if not 0 <= settings.telemetry_permissions <= 0xFF:
        raise ConfigError("telemetry_permissions must be 0..255")
    if settings.identity_key:
        try:
            raw = bytes.fromhex(settings.identity_key)
        except ValueError as exc:
            raise ConfigError(f"identity_key must be hex: {exc}") from exc
        if len(raw) not in (32, 64):
            raise ConfigError("identity_key must be 32 bytes (64 hex) or 64 bytes (128 hex)")
    try:
        encode_item(1, "voltage", settings.battery_voltage)
    except CayenneLPPError as exc:
        raise ConfigError(f"battery_voltage: {exc}") from exc
    if not isinstance(settings.items, list):
        raise ConfigError("items must be a list")
    for item in settings.items:
        if not isinstance(item, dict) or "lpp_type" not in item:
            raise ConfigError(f"each item needs an 'lpp_type': {item!r}")
