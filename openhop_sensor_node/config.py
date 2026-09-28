"""Plugin configuration loading.

Precedence: environment variables (uppercased key) override values in
``$OPENHOP_PLUGIN_DATA/config.json``, which override built-in defaults. The
plugin manager seeds ``config.json`` from the shipped ``config.default.json`` on
install (see docs/plugins.md, "Plugin configuration"). A partial
``home_assistant`` block is merged over its defaults; ``HOME_ASSISTANT_URL`` /
``HOME_ASSISTANT_TOKEN`` override its url/token.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .cayenne_lpp import LPP_TYPES, CayenneLPPError, encode_item
from .home_assistant import UNIT_CONVERSIONS, HomeAssistantConfig
from .sensors import SOURCE_HOME_ASSISTANT, SOURCES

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
    # Only used by items with "source": "home_assistant". token = HA long-lived
    # access token (HA profile -> Security).
    "home_assistant": {
        "url": "",
        "token": "",
        "poll_interval_seconds": 30.0,
        "max_age_seconds": 600.0,
        "timeout_seconds": 10.0,
    },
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
    home_assistant: HomeAssistantConfig
    items: list[dict[str, Any]]
    log_level: str

    @classmethod
    def load(cls, config: dict[str, Any] | None = None) -> Settings:
        raw = dict(DEFAULTS)
        raw.update(_load_config_file() if config is None else config)
        ha_raw = raw.get("home_assistant")
        if not isinstance(ha_raw, dict):
            raise ConfigError("home_assistant must be an object")
        raw["home_assistant"] = {**DEFAULTS["home_assistant"], **ha_raw}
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
                home_assistant=HomeAssistantConfig(
                    url=str(raw["home_assistant"]["url"] or "").strip(),
                    token=str(raw["home_assistant"]["token"] or "").strip(),
                    poll_interval_seconds=float(raw["home_assistant"]["poll_interval_seconds"]),
                    max_age_seconds=float(raw["home_assistant"]["max_age_seconds"]),
                    timeout_seconds=float(raw["home_assistant"]["timeout_seconds"]),
                ),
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
    for key, env_name in (("url", "HOME_ASSISTANT_URL"), ("token", "HOME_ASSISTANT_TOKEN")):
        env = os.getenv(env_name)
        if env:
            raw["home_assistant"][key] = env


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
        _validate_item(item)
    if any(item.get("source") == SOURCE_HOME_ASSISTANT for item in settings.items):
        _validate_home_assistant(settings.home_assistant)


def _validate_item(item: dict[str, Any]) -> None:
    name = item.get("name", item["lpp_type"])
    source = item.get("source", "random")
    if source not in SOURCES:
        raise ConfigError(f"item {name!r}: unknown source {source!r}; valid: {list(SOURCES)}")
    if source != SOURCE_HOME_ASSISTANT:
        return
    entity_id = item.get("entity_id")
    if not isinstance(entity_id, str) or "." not in entity_id.strip("."):
        raise ConfigError(f"item {name!r}: needs an 'entity_id' like 'sensor.living_room'")
    for key in ("attribute", "unit"):
        if item.get(key) is not None and not isinstance(item[key], str):
            raise ConfigError(f"item {name!r}: {key} must be a string")
    unit = item.get("unit")
    if unit and item["lpp_type"] in LPP_TYPES and unit not in UNIT_CONVERSIONS[item["lpp_type"]]:
        raise ConfigError(
            f"item {name!r}: unit {unit!r} not convertible for {item['lpp_type']} "
            f"(known: {sorted(UNIT_CONVERSIONS[item['lpp_type']])})"
        )


def _validate_home_assistant(ha: HomeAssistantConfig) -> None:
    if not ha.url.startswith(("http://", "https://")):
        raise ConfigError("home_assistant.url must be an http(s):// URL")
    if not ha.token:
        raise ConfigError("home_assistant.token is required (HA long-lived access token)")
    for key in ("poll_interval_seconds", "max_age_seconds", "timeout_seconds"):
        if getattr(ha, key) <= 0:
            raise ConfigError(f"home_assistant.{key} must be > 0")
