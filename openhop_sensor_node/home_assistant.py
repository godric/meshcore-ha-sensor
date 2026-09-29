"""Home Assistant value source (phase 2).

Telemetry is answered synchronously on the RF path (``openhop_core``'s request
handler calls :meth:`SensorNode.telemetry_lpp`), so Home Assistant is never
queried per request. A background :class:`HomeAssistantPoller` fetches each
mapped entity through HA's REST API (``GET /api/states/<entity_id>`` with a
long-lived access token) and caches the latest value; item providers only read
that cache.

An item's value is *unavailable* — and the item is omitted from the telemetry
response, like firmware omits an absent sensor — when it has never been fetched,
is older than ``max_age_seconds``, HA reports a non-numeric state
(``unavailable``/``unknown``), its unit cannot be converted to the CayenneLPP
unit, or it is outside the LPP type's encodable range. Transport errors (HA
unreachable) keep serving the last good value until it ages out.

Items without an ``lpp_type`` take it from the entity's ``device_class``
(:data:`DEVICE_CLASS_LPP_TYPES`), re-resolved on every fetch; a class with no
LPP type (or none at all) is sent unitless (:func:`fallback_lpp_type`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .cayenne_lpp import LPP_TYPES, CayenneLPPError, encode_item

logger = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 1 << 20  # one entity state; far below this in practice


def _identity(v: float) -> float:
    return v


# HA unit_of_measurement -> converter into the unit CayenneLPP encodes for that
# type (see cayenne_lpp.LPP_TYPES). A missing unit is taken as already canonical.
UNIT_CONVERSIONS: dict[str, dict[str, Callable[[float], float]]] = {
    "temperature": {
        "°C": _identity,
        "°F": lambda v: (v - 32.0) * 5.0 / 9.0,
        "K": lambda v: v - 273.15,
    },
    "relative_humidity": {"%": _identity},
    "barometric_pressure": {
        "hPa": _identity,
        "mbar": _identity,
        "Pa": lambda v: v / 100.0,
        "kPa": lambda v: v * 10.0,
        "bar": lambda v: v * 1000.0,
        "cbar": lambda v: v * 10.0,
        "mmHg": lambda v: v * 1.333224,
        "inHg": lambda v: v * 33.863886,
        "psi": lambda v: v * 68.947573,
    },
    "voltage": {"V": _identity, "mV": lambda v: v / 1000.0, "kV": lambda v: v * 1000.0},
    "current": {"A": _identity, "mA": lambda v: v / 1000.0},
    "power": {
        "W": _identity,
        "mW": lambda v: v / 1000.0,
        "kW": lambda v: v * 1000.0,
        "MW": lambda v: v * 1_000_000.0,
    },
    "luminosity": {"lx": _identity},
    "percentage": {"%": _identity},
    "concentration": {"ppm": _identity, "ppb": lambda v: v / 1000.0},
    "direction": {"°": _identity},
    "distance": {
        "m": _identity,
        "mm": lambda v: v / 1000.0,
        "cm": lambda v: v / 100.0,
        "km": lambda v: v * 1000.0,
        "in": lambda v: v * 0.0254,
        "ft": lambda v: v * 0.3048,
        "yd": lambda v: v * 0.9144,
        "mi": lambda v: v * 1609.344,
    },
    "energy": {
        "kWh": _identity,
        "Wh": lambda v: v / 1000.0,
        "MWh": lambda v: v * 1000.0,
        "MJ": lambda v: v / 3.6,
        "GJ": lambda v: v * 1000.0 / 3.6,
    },
    "frequency": {
        "Hz": _identity,
        "kHz": lambda v: v * 1e3,
        "MHz": lambda v: v * 1e6,
        "GHz": lambda v: v * 1e9,
    },
    "altitude": {"m": _identity, "km": lambda v: v * 1000.0, "ft": lambda v: v * 0.3048},
}

# Unitless LPP types: any HA unit is accepted and the number is sent unconverted
# (the receiver sees only the number — e.g. wind speed in the entity's km/h).
PASSTHROUGH_TYPES = frozenset({"analog_input", "generic_sensor"})

# HA sensor device_class -> lpp_type, for items that omit lpp_type. Classes
# without a matching LPP type (wind_speed, uv index with no class, …) fall back
# to a unitless type, see fallback_lpp_type.
DEVICE_CLASS_LPP_TYPES: dict[str, str] = {
    "temperature": "temperature",
    "humidity": "relative_humidity",
    "pressure": "barometric_pressure",
    "atmospheric_pressure": "barometric_pressure",
    "voltage": "voltage",
    "current": "current",
    "power": "power",
    "illuminance": "luminosity",
    "battery": "percentage",
    "moisture": "percentage",
    "carbon_dioxide": "concentration",
    "carbon_monoxide": "concentration",
    "volatile_organic_compounds_parts": "concentration",
    "wind_direction": "direction",
    "precipitation": "distance",
    "distance": "distance",
    "energy": "energy",
    "frequency": "frequency",
}


def fallback_lpp_type(value: float) -> str:
    """Unitless type for an entity whose ``device_class`` has no LPP type.

    ``analog_input`` keeps 0.01 resolution but only spans ±327.67; larger
    values go out as ``generic_sensor`` (unsigned integer, truncated).
    """
    try:
        encode_item(1, "analog_input", value)
    except CayenneLPPError:
        return "generic_sensor"
    return "analog_input"


def unit_error(lpp_type: str, unit: str | None) -> str | None:
    """Why ``unit`` can't be converted for ``lpp_type``, or None if it can."""
    if not unit or lpp_type in PASSTHROUGH_TYPES:
        return None
    known = UNIT_CONVERSIONS[lpp_type]
    if unit in known:
        return None
    return f"unit {unit!r} not convertible for {lpp_type} (known: {sorted(known)})"


class HomeAssistantError(RuntimeError):
    """Fetching an entity state failed (network, auth, missing entity, bad body)."""


class ValueUnavailable(ValueError):
    """The fetched state cannot be served as this item's telemetry value."""


@dataclass(frozen=True)
class HomeAssistantConfig:
    url: str
    token: str
    poll_interval_seconds: float
    max_age_seconds: float
    timeout_seconds: float


class HomeAssistantClient:
    """Minimal blocking HA REST client (stdlib only; run it off the event loop)."""

    def __init__(self, url: str, token: str, timeout_seconds: float) -> None:
        self._base = url.rstrip("/")
        self._token = token
        self._timeout = timeout_seconds

    def get_state(self, entity_id: str) -> dict[str, Any]:
        url = f"{self._base}/api/states/{urllib.parse.quote(entity_id, safe='')}"
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                body = resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise HomeAssistantError("HTTP 401 unauthorized (check the access token)") from exc
            if exc.code == 404:
                raise HomeAssistantError(f"entity {entity_id!r} not found (HTTP 404)") from exc
            raise HomeAssistantError(f"HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise HomeAssistantError(f"cannot reach {self._base}: {reason}") from exc
        if len(body) > MAX_RESPONSE_BYTES:
            raise HomeAssistantError(f"state body exceeds {MAX_RESPONSE_BYTES} bytes")
        try:
            state = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HomeAssistantError(f"invalid JSON state: {exc}") from exc
        if not isinstance(state, dict):
            raise HomeAssistantError("state is not a JSON object")
        return state


def extract_value(
    state: dict[str, Any],
    lpp_type: str | None,
    attribute: str | None = None,
    unit: str | None = None,
) -> tuple[str, float]:
    """``(lpp_type, value)`` of ``state``, value in the type's CayenneLPP unit.

    Reads ``state["state"]`` — or ``attributes[attribute]`` when given. The
    source unit is ``unit`` if configured, else the entity's
    ``unit_of_measurement`` (only for the main state; attributes carry none).
    ``lpp_type=None`` infers the type from the entity's ``device_class``,
    falling back to a unitless type (:func:`fallback_lpp_type`).
    """
    attributes = state.get("attributes")
    if not isinstance(attributes, dict):
        attributes = {}
    if lpp_type is None:
        device_class = attributes.get("device_class")
        lpp_type = DEVICE_CLASS_LPP_TYPES.get(device_class) if device_class else None
        fallback = lpp_type is None
    else:
        fallback = False
    if attribute:
        if attribute not in attributes:
            raise ValueUnavailable(f"attribute {attribute!r} missing")
        raw = attributes[attribute]
        source_unit = unit
    else:
        raw = state.get("state")
        source_unit = unit if unit is not None else attributes.get("unit_of_measurement")

    if isinstance(raw, bool):
        raise ValueUnavailable(f"non-numeric value {raw!r}")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueUnavailable(f"non-numeric value {raw!r}") from None
    if not math.isfinite(value):
        raise ValueUnavailable(f"non-finite value {raw!r}")
    if fallback:
        lpp_type = fallback_lpp_type(value)
    problem = unit_error(lpp_type, source_unit)
    if problem:
        raise ValueUnavailable(problem)
    if source_unit and lpp_type not in PASSTHROUGH_TYPES:
        value = UNIT_CONVERSIONS[lpp_type][source_unit](value)
    return lpp_type, value


@dataclass(frozen=True)
class _Binding:
    name: str
    lpp_type: str | None  # None = infer from device_class
    channel: int
    entity_id: str
    attribute: str | None
    unit: str | None


class HomeAssistantPoller:
    """Polls bound HA entities in the background and caches their values."""

    def __init__(
        self,
        config: HomeAssistantConfig,
        client: HomeAssistantClient | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._client = client or HomeAssistantClient(
            config.url, config.token, config.timeout_seconds
        )
        self._clock = clock
        self._bindings: list[_Binding] = []
        # binding idx -> (lpp_type, value, fetched_at)
        self._cache: dict[int, tuple[str, float, float]] = {}
        self._status: dict[str, str] = {}  # log key -> last reported problem ("" = ok)

    @property
    def entity_ids(self) -> list[str]:
        return sorted({b.entity_id for b in self._bindings})

    def bind(
        self,
        *,
        name: str,
        lpp_type: str | None,
        channel: int,
        entity_id: str,
        attribute: str | None = None,
        unit: str | None = None,
    ) -> Callable[[], tuple[str, float] | None]:
        """Register an item; return its provider (cached reading or ``None``)."""
        if lpp_type is not None and lpp_type not in LPP_TYPES:
            raise ValueError(f"item {name!r}: unknown lpp_type {lpp_type!r}")
        problem = unit_error(lpp_type, unit) if lpp_type else None
        if problem:
            raise ValueError(f"item {name!r}: {problem}")
        idx = len(self._bindings)
        self._bindings.append(_Binding(name, lpp_type, channel, entity_id, attribute, unit))
        return lambda: self._read(idx)

    def _read(self, idx: int) -> tuple[str, float] | None:
        entry = self._cache.get(idx)
        if entry is None:
            return None
        lpp_type, value, fetched_at = entry
        if self._clock() - fetched_at > self.config.max_age_seconds:
            return None
        return lpp_type, value

    def fetch_all(self) -> dict[str, dict[str, Any] | HomeAssistantError]:
        """Blocking: fetch every bound entity once (each entity at most once)."""
        results: dict[str, dict[str, Any] | HomeAssistantError] = {}
        for entity_id in self.entity_ids:
            try:
                results[entity_id] = self._client.get_state(entity_id)
            except HomeAssistantError as exc:
                results[entity_id] = exc
        return results

    def apply(self, results: dict[str, dict[str, Any] | HomeAssistantError]) -> None:
        """Update the cache from :meth:`fetch_all` results (call on the loop thread)."""
        now = self._clock()
        for entity_id, result in results.items():
            if isinstance(result, HomeAssistantError):
                self._report(entity_id, f"fetch failed: {result}")
            else:
                self._report(entity_id, "")
        for idx, b in enumerate(self._bindings):
            result = results.get(b.entity_id)
            if result is None or isinstance(result, HomeAssistantError):
                continue  # keep the last good value until it ages out
            key = f"{b.name} ({b.entity_id})"
            try:
                lpp_type, value = extract_value(result, b.lpp_type, b.attribute, b.unit)
                encode_item(b.channel, lpp_type, value)  # must be encodable
            except (ValueUnavailable, CayenneLPPError) as exc:
                self._cache.pop(idx, None)
                self._report(key, f"unavailable: {exc}")
                continue
            self._cache[idx] = (lpp_type, value, now)
            self._report(key, "")

    def poll_once(self) -> None:
        self.apply(self.fetch_all())

    async def run(self, stop: asyncio.Event) -> None:
        """Poll until ``stop`` is set; fetches run in a worker thread."""
        while not stop.is_set():
            self.apply(await asyncio.to_thread(self.fetch_all))
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.config.poll_interval_seconds)
            except asyncio.TimeoutError:
                pass

    def _report(self, key: str, problem: str) -> None:
        """Log only on state changes so a down HA doesn't flood the plugin log."""
        previous = self._status.get(key)
        if problem == previous:
            return
        self._status[key] = problem
        if problem:
            logger.warning("home assistant: %s: %s", key, problem)
        elif previous:
            logger.info("home assistant: %s: recovered", key)
