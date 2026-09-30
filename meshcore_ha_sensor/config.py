"""Configuration loading.

Precedence: environment variables (uppercased key) override values in the YAML
config file (``--config``, default ``config.yaml``), which override built-in
defaults. Partial ``companion`` and ``home_assistant`` blocks are merged over
their defaults; ``HOME_ASSISTANT_URL`` / ``HOME_ASSISTANT_TOKEN`` override the
Home Assistant url/token. ``companion.host`` is required.
"""

from __future__ import annotations

import math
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
# Keys an item may have (the source decides which of them apply).
ITEM_KEYS = (
    "name", "source", "lpp_type", "channel", "min", "max", "entity_id", "attribute", "unit",
)

DEFAULTS: dict[str, Any] = {
    "node_name": "ha-sensor",
    # Where the generated sensor identity is kept. Relative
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
    "advert_interval_seconds": 3600.0,
    # Bytes each repeater adds to the path of this node's SENSOR advert as it
    # floods: 0 = 1 byte, 1 = 2 bytes, 2 = 3 bytes (MeshCore path_hash_mode).
    # Replies always use the requester's size, like firmware.
    "path_hash_mode": 0,
    # Public keys (64 hex chars each) allowed to request telemetry. Empty = any
    # node the companion knows (public).
    "allowed_requesters": [],
    # The MeshCore companion (WiFi/TCP firmware) used as the radio. host is required.
    "companion": {"host": "", "port": DEFAULT_COMPANION_PORT},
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


@dataclass(frozen=True)
class CompanionConfig:
    host: str
    port: int


@dataclass
class Settings:
    node_name: str
    data_dir: Path | None
    identity_key: str
    latitude: float | None
    longitude: float | None
    telemetry_permissions: int
    advert_interval_seconds: float
    path_hash_mode: int
    allowed_requesters: tuple[bytes, ...]
    companion: CompanionConfig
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
        _reject_unknown_keys("config", config, DEFAULTS)
        raw = dict(DEFAULTS)
        raw.update(config)
        for block in ("companion", "home_assistant"):
            value = raw.get(block)
            if not isinstance(value, dict):
                raise ConfigError(f"{block} must be a mapping")
            _reject_unknown_keys(block, value, DEFAULTS[block])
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
                advert_interval_seconds=float(raw["advert_interval_seconds"]),
                path_hash_mode=_parse_path_hash_mode(raw["path_hash_mode"]),
                allowed_requesters=_parse_allowed_requesters(raw["allowed_requesters"]),
                companion=_parse_companion(raw["companion"]),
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


def _reject_unknown_keys(where: str, given: dict[str, Any], known: Any) -> None:
    """A typo or a key from an older version must not be silently ignored."""
    unknown = sorted(str(key) for key in given if key not in known)
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {unknown}; valid: {sorted(known)}")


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


def _parse_companion(raw: dict[str, Any]) -> CompanionConfig:
    host = str(raw["host"] or "").strip()
    if not host:
        raise ConfigError("companion.host is required (the companion's IP address or hostname)")
    port = raw["port"]
    if isinstance(port, bool):
        raise ConfigError("companion.port must be an integer")
    port = int(port)
    if not 1 <= port <= 0xFFFF:
        raise ConfigError("companion.port must be 1..65535")
    return CompanionConfig(host=host, port=port)


def _parse_path_hash_mode(value: Any) -> int:
    if isinstance(value, bool) or value not in (0, 1, 2):
        raise ConfigError(
            f"path_hash_mode must be 0 (1-byte), 1 (2-byte) or 2 (3-byte), got {value!r}"
        )
    return int(value)


def _parse_allowed_requesters(value: Any) -> tuple[bytes, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ConfigError("allowed_requesters must be a list of public keys")
    keys: dict[bytes, None] = {}  # ordered, de-duplicated
    for entry in value:
        if not isinstance(entry, str):
            raise ConfigError(
                f"allowed_requesters: {entry!r} must be a quoted 64-hex-character public key"
            )
        try:
            key = bytes.fromhex(entry.strip())
        except ValueError:
            key = b""
        if len(key) != 32:
            raise ConfigError(
                f"allowed_requesters: {entry!r} is not a public key (64 hex characters)"
            )
        keys[key] = None
    return tuple(keys)


def _apply_env_overrides(raw: dict[str, Any]) -> None:
    scalar_keys = {
        "node_name": str,
        "latitude": float,
        "longitude": float,
        "telemetry_permissions": int,
        "advert_interval_seconds": float,
        "path_hash_mode": int,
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
    if not _is_positive_duration(settings.advert_interval_seconds):
        raise ConfigError("advert_interval_seconds must be a finite number > 0")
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
    if not settings.items:
        raise ConfigError("items: configure at least one item to report")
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
    _reject_unknown_keys(f"item {name!r}", item, ITEM_KEYS)
    if source not in SOURCES:
        raise ConfigError(f"item {name!r}: unknown source {source!r}; valid: {list(SOURCES)}")
    if lpp_type is not None and not isinstance(lpp_type, str):
        raise ConfigError(f"item {name!r}: lpp_type must be a string, got {lpp_type!r}")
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
        for key in ("min", "max"):
            if key in item and not _is_finite_number(item[key]):
                raise ConfigError(f"item {name!r}: {key} must be a finite number")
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


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
    )


def _validate_home_assistant(ha: HomeAssistantConfig) -> None:
    if not ha.url.startswith(("http://", "https://")):
        raise ConfigError("home_assistant.url must be an http(s):// URL")
    if not ha.token:
        raise ConfigError("home_assistant.token is required (HA long-lived access token)")
    for key in ("max_age_seconds", "timeout_seconds"):
        if not _is_positive_duration(getattr(ha, key)):
            raise ConfigError(f"home_assistant.{key} must be a finite number > 0")


def _is_positive_duration(value: float) -> bool:
    return math.isfinite(value) and value > 0
