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

from .cayenne_lpp import CayenneLPPError, encode_item

logger = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 1 << 20  # one entity state; far below this in practice


def _identity(v: float) -> float:
    return v


# HA unit_of_measurement -> converter into the unit CayenneLPP encodes for that
# type (°C, %RH, hPa, V, A, W). A missing unit is taken as already canonical.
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
}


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
    lpp_type: str,
    attribute: str | None = None,
    unit: str | None = None,
) -> float:
    """Numeric value of ``state`` in ``lpp_type``'s CayenneLPP unit.

    Reads ``state["state"]`` — or ``attributes[attribute]`` when given. The
    source unit is ``unit`` if configured, else the entity's
    ``unit_of_measurement`` (only for the main state; attributes carry none).
    """
    attributes = state.get("attributes")
    if not isinstance(attributes, dict):
        attributes = {}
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

    if source_unit:
        convert = UNIT_CONVERSIONS[lpp_type].get(source_unit)
        if convert is None:
            raise ValueUnavailable(
                f"unit {source_unit!r} not convertible for {lpp_type} "
                f"(known: {sorted(UNIT_CONVERSIONS[lpp_type])})"
            )
        value = convert(value)
    return value


@dataclass(frozen=True)
class _Binding:
    name: str
    lpp_type: str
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
        self._cache: dict[int, tuple[float, float]] = {}  # binding idx -> (value, fetched_at)
        self._status: dict[str, str] = {}  # log key -> last reported problem ("" = ok)

    @property
    def entity_ids(self) -> list[str]:
        return sorted({b.entity_id for b in self._bindings})

    def bind(
        self,
        *,
        name: str,
        lpp_type: str,
        channel: int,
        entity_id: str,
        attribute: str | None = None,
        unit: str | None = None,
    ) -> Callable[[], float | None]:
        """Register an item; return its provider (cached value or ``None``)."""
        if unit and unit not in UNIT_CONVERSIONS[lpp_type]:
            raise ValueError(
                f"item {name!r}: unit {unit!r} not convertible for {lpp_type} "
                f"(known: {sorted(UNIT_CONVERSIONS[lpp_type])})"
            )
        idx = len(self._bindings)
        self._bindings.append(_Binding(name, lpp_type, channel, entity_id, attribute, unit))
        return lambda: self._read(idx)

    def _read(self, idx: int) -> float | None:
        entry = self._cache.get(idx)
        if entry is None:
            return None
        value, fetched_at = entry
        if self._clock() - fetched_at > self.config.max_age_seconds:
            return None
        return value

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
                value = extract_value(result, b.lpp_type, b.attribute, b.unit)
                encode_item(b.channel, b.lpp_type, value)  # must be encodable
            except (ValueUnavailable, CayenneLPPError) as exc:
                self._cache.pop(idx, None)
                self._report(key, f"unavailable: {exc}")
                continue
            self._cache[idx] = (value, now)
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
