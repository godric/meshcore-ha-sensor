"""Configuration loading.

Precedence: environment variables (uppercased key) override values in the YAML
config file (``--config``, default ``config.yaml``), which override built-in
defaults. Partial ``transport`` and ``home_assistant`` blocks are merged over
their defaults; ``HOME_ASSISTANT_URL`` / ``HOME_ASSISTANT_TOKEN`` override the
Home Assistant url/token.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .cayenne_lpp import LPP_TYPES
from .home_assistant import HomeAssistantConfig, unit_error
from .sensors import SOURCE_HOME_ASSISTANT, SOURCES, item_channel

DEFAULT_CONFIG_PATH = "config.yaml"
# Stock MeshCore companion firmware's TCP_PORT (examples/companion_radio/main.cpp).
DEFAULT_COMPANION_PORT = 5000
TRANSPORT_NONE = "none"
TRANSPORT_COMPANION = "companion_raw"
_TRANSPORT_ALIASES = {
    "none": TRANSPORT_NONE,
    "loopback": TRANSPORT_NONE,
    "demo": TRANSPORT_NONE,
    "companion_raw": TRANSPORT_COMPANION,
    "companion": TRANSPORT_COMPANION,
    "raw": TRANSPORT_COMPANION,
}

DEFAULTS: dict[str, Any] = {
    "node_name": "openhop-sensor",
    # Where the generated sensor identity and learned senders are kept. Relative
    # paths resolve against the config file's directory; unset = that directory.
    "data_dir": None,
    # Optional fixed sensor identity (hex seed). Empty = generate + persist under
    # data_dir/sensor_identity.hex.
    "identity_key": "",
    # Optional node location (degrees): advertised, and sent as GPS on
    # telemetry channel 1. null (or 0, 0) = no location.
    "latitude": None,
    "longitude": None,
    "telemetry_permissions": 7,
    "poll_interval_seconds": 10.0,
    "advert_interval_seconds": 3600.0,
    "transport": {
        "mode": TRANSPORT_NONE,
        "companion_host": "",
        "companion_port": DEFAULT_COMPANION_PORT,
    },
    # Only used by items with "source": "home_assistant". token = HA long-lived
    # access token (HA profile -> Security). max_age_seconds: how long the last
    # values are still served after the WebSocket connection to HA drops.
    # timeout_seconds: connect + authenticate + subscribe.
    "home_assistant": {
        "url": "",
        "token": "",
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
    data_dir: Path | None
    identity_key: str
    latitude: float | None
    longitude: float | None
    telemetry_permissions: int
    poll_interval_seconds: float
    advert_interval_seconds: float
    transport: dict[str, Any]
    home_assistant: HomeAssistantConfig
    items: list[dict[str, Any]]
    log_level: str

    @property
    def location(self) -> tuple[float, float] | None:
        """``(latitude, longitude)``, or None when unset (null, or 0, 0)."""
        if self.latitude is None or self.longitude is None:
            return None
        if self.latitude == 0 and self.longitude == 0:
            return None
        return self.latitude, self.longitude

    @classmethod
    def from_file(cls, path: str | Path) -> Settings:
        """Load from a YAML file; ``data_dir`` defaults to the file's directory."""
        path = Path(path).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise ConfigError(f"config file not found: {path}") from exc
        except OSError as exc:
            raise ConfigError(f"could not read {path}: {exc}") from exc
        try:
            value = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
        if value is None:
            value = {}
        if not isinstance(value, dict):
            raise ConfigError(f"{path} must contain a YAML mapping")
        return cls.load(value, base_dir=path.resolve().parent)

    @classmethod
    def load(cls, config: dict[str, Any], *, base_dir: Path | None = None) -> Settings:
        """Build settings from a parsed config mapping.

        ``base_dir`` anchors a relative ``data_dir`` and is the default data
        directory; with neither, nothing is persisted (fresh identity each run).
        """
        raw = dict(DEFAULTS)
        raw.update(config)
        for block in ("transport", "home_assistant"):
            value = raw.get(block)
            if not isinstance(value, dict):
                raise ConfigError(f"{block} must be a mapping")
            raw[block] = {**DEFAULTS[block], **value}
        _apply_env_overrides(raw)
        try:
            settings = cls(
                node_name=str(raw["node_name"]).strip() or DEFAULTS["node_name"],
                data_dir=_resolve_data_dir(raw.get("data_dir"), base_dir),
                identity_key=str(raw.get("identity_key", "") or "").strip(),
                latitude=_optional_float(raw.get("latitude")),
                longitude=_optional_float(raw.get("longitude")),
                telemetry_permissions=int(raw["telemetry_permissions"]),
                poll_interval_seconds=float(raw["poll_interval_seconds"]),
                advert_interval_seconds=float(raw["advert_interval_seconds"]),
                transport=_parse_transport(raw["transport"]),
                home_assistant=HomeAssistantConfig(
                    url=str(raw["home_assistant"]["url"] or "").strip(),
                    token=str(raw["home_assistant"]["token"] or "").strip(),
                    max_age_seconds=float(raw["home_assistant"]["max_age_seconds"]),
                    timeout_seconds=float(raw["home_assistant"]["timeout_seconds"]),
                ),
                items=list(raw["items"] or []),
                log_level=str(raw["log_level"]).upper(),
            )
        except (TypeError, ValueError) as exc:
            if isinstance(exc, ConfigError):
                raise
            raise ConfigError(f"invalid configuration: {exc}") from exc
        _validate(settings)
        return settings


def _optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise TypeError(f"expected a number, got {value!r}")
    return float(value)


def _resolve_data_dir(value: Any, base_dir: Path | None) -> Path | None:
    if value is None or str(value).strip() == "":
        return base_dir
    path = Path(str(value).strip()).expanduser()
    if not path.is_absolute() and base_dir is not None:
        path = base_dir / path
    return path


def _parse_transport(raw: dict[str, Any]) -> dict[str, Any]:
    mode = str(raw["mode"] or TRANSPORT_NONE).strip().lower()
    if mode not in _TRANSPORT_ALIASES:
        raise ConfigError(
            f"unknown transport.mode {mode!r}; use {TRANSPORT_NONE!r} (local demo) or "
            f"{TRANSPORT_COMPANION!r} (sensor node via a MeshCore companion over TCP)"
        )
    mode = _TRANSPORT_ALIASES[mode]
    host = str(raw["companion_host"] or "").strip()
    port = raw["companion_port"]
    if isinstance(port, bool):
        raise ConfigError("transport.companion_port must be an integer")
    port = int(port)
    if mode == TRANSPORT_COMPANION:
        if not host:
            raise ConfigError(
                "transport.companion_host is required for mode companion_raw "
                "(the companion's IP address or hostname)"
            )
        if not 0 <= port <= 0xFFFF:
            raise ConfigError("transport.companion_port must be 0..65535")
    return {"mode": mode, "companion_host": host, "companion_port": port}


def _apply_env_overrides(raw: dict[str, Any]) -> None:
    scalar_keys = {
        "node_name": str,
        "latitude": float,
        "longitude": float,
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
    if (settings.latitude is None) != (settings.longitude is None):
        raise ConfigError("set both latitude and longitude, or neither")
    if settings.latitude is not None and not -90 <= settings.latitude <= 90:
        raise ConfigError("latitude must be -90..90")
    if settings.longitude is not None and not -180 <= settings.longitude <= 180:
        raise ConfigError("longitude must be -180..180")
    if not isinstance(settings.items, list):
        raise ConfigError("items must be a list")
    for item in settings.items:
        if not isinstance(item, dict):
            raise ConfigError(f"each item must be an object: {item!r}")
        _validate_item(item)
    if any(item.get("source") == SOURCE_HOME_ASSISTANT for item in settings.items):
        _validate_home_assistant(settings.home_assistant)


def _validate_item(item: dict[str, Any]) -> None:
    lpp_type = item.get("lpp_type") or None
    name = item.get("name") or item.get("entity_id") or lpp_type
    source = item.get("source", "random")
    if source not in SOURCES:
        raise ConfigError(f"item {name!r}: unknown source {source!r}; valid: {list(SOURCES)}")
    if lpp_type is not None and lpp_type not in LPP_TYPES:
        raise ConfigError(
            f"item {name!r}: unknown lpp_type {lpp_type!r}; valid: {sorted(LPP_TYPES)}"
        )
    try:
        item_channel(item)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    if source != SOURCE_HOME_ASSISTANT:
        if lpp_type is None:
            raise ConfigError(f"each item needs an 'lpp_type': {item!r}")
        return
    entity_id = item.get("entity_id")
    if not isinstance(entity_id, str) or "." not in entity_id.strip("."):
        raise ConfigError(f"item {name!r}: needs an 'entity_id' like 'sensor.living_room'")
    for key in ("attribute", "unit"):
        if item.get(key) is not None and not isinstance(item[key], str):
            raise ConfigError(f"item {name!r}: {key} must be a string")
    if item.get("attribute") and lpp_type is None:
        # device_class describes the entity's state, not its attributes.
        raise ConfigError(f"item {name!r}: 'attribute' needs an explicit 'lpp_type'")
    problem = unit_error(lpp_type, item.get("unit")) if lpp_type else None
    if problem:
        raise ConfigError(f"item {name!r}: {problem}")


def _validate_home_assistant(ha: HomeAssistantConfig) -> None:
    if not ha.url.startswith(("http://", "https://")):
        raise ConfigError("home_assistant.url must be an http(s):// URL")
    if not ha.token:
        raise ConfigError("home_assistant.token is required (HA long-lived access token)")
    for key in ("max_age_seconds", "timeout_seconds"):
        if getattr(ha, key) <= 0:
            raise ConfigError(f"home_assistant.{key} must be > 0")
