"""Home Assistant value source.

Telemetry is answered synchronously on the RF path (``openhop_core``'s request
handler calls :meth:`SensorNode.telemetry_lpp`), so Home Assistant is never
queried per request. A background :class:`HomeAssistantSource` holds a
WebSocket connection (``hass-client``, long-lived access token) with a
``subscribe_entities`` subscription for the mapped entities. HA pushes their
current state, then every change, and each item's latest value is cached. Item
providers only read that cache.

An item's value is *unavailable*, and the item is left out of the telemetry
response (like firmware leaves out an absent sensor), when: the entity has not
been received, does not exist or was removed; HA reports a non-numeric state
(``unavailable``/``unknown``); its unit cannot be converted to the CayenneLPP
unit; it is outside the LPP type's encodable range; or the connection to HA has
been down for longer than ``max_age_seconds``. While the connection is down the
last values keep being served until that limit, and it reconnects with backoff.

Items without an ``lpp_type`` take it from the entity's ``device_class``
(:data:`DEVICE_CLASS_LPP_TYPES`), re-resolved on every update; a class with no
LPP type (or none at all) is sent unitless (:func:`fallback_lpp_type`).
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import aiohttp
from hass_client import HomeAssistantClient
from hass_client.exceptions import ConnectionFailed

from .cayenne_lpp import LPP_TYPES, CayenneLPPError, encode_item

logger = logging.getLogger(__name__)

# Delay before each reconnect attempt; the last one repeats. Reset once connected.
RECONNECT_DELAYS = (1.0, 2.0, 5.0, 10.0, 30.0, 60.0)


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


class ValueUnavailable(ValueError):
    """The received state cannot be served as this item's telemetry value."""


@dataclass(frozen=True)
class HomeAssistantConfig:
    url: str
    token: str
    max_age_seconds: float  # keep serving last values this long after losing HA
    timeout_seconds: float  # connect + authenticate + subscribe


def websocket_url(url: str) -> str:
    """HA's WebSocket API endpoint for its ``http(s)://`` base URL."""
    scheme, _, rest = url.rstrip("/").partition("://")
    return f"{'wss' if scheme == 'https' else 'ws'}://{rest}/api/websocket"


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


class _ConnectionLost(Exception):
    """An established subscription dropped (``cause`` says why)."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__(str(cause))
        self.cause = cause


def _describe(exc: BaseException) -> str:
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


class HomeAssistantSource:
    """Keeps bound HA entities' values current over HA's WebSocket API.

    :meth:`run` owns the connection and feeds :meth:`on_connected`,
    :meth:`on_event` and :meth:`on_disconnected`, all on the event loop thread.
    """

    def __init__(
        self,
        config: HomeAssistantConfig,
        clock: Callable[[], float] = time.monotonic,
        reconnect_delays: Sequence[float] = RECONNECT_DELAYS,
    ) -> None:
        self.config = config
        self._clock = clock
        self._reconnect_delays = reconnect_delays
        self._bindings: list[_Binding] = []
        self._cache: dict[int, tuple[str, float]] = {}  # binding idx -> reading
        # entity_id -> {"state": ..., "attributes": {...}}, rebuilt from each snapshot
        self._states: dict[str, dict[str, Any]] = {}
        self._awaiting_snapshot = False
        self._live = False  # subscribed and holding a current snapshot
        self._lost_at: float | None = None  # clock() when a live feed was lost
        self._status: dict[str, str] = {}  # log key -> last reported problem ("" = ok)

    @property
    def entity_ids(self) -> list[str]:
        return sorted({b.entity_id for b in self._bindings})

    @property
    def live(self) -> bool:
        """Subscribed to HA and holding its current states."""
        return self._live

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
        reading = self._cache.get(idx)
        if reading is None or self._live:
            return reading
        if self._lost_at is None or self._clock() - self._lost_at > self.config.max_age_seconds:
            return None
        return reading

    # ------------------------------------------------------------- feed events
    def on_connected(self) -> None:
        """A subscription is being set up; its first event is the full snapshot."""
        self._awaiting_snapshot = True

    def on_disconnected(self) -> None:
        self._awaiting_snapshot = False
        if self._live:
            self._live = False
            self._lost_at = self._clock()

    def on_event(self, event: dict[str, Any]) -> None:
        """Apply one ``subscribe_entities`` event (HA's compressed state format).

        ``a``: entity_id -> full state (``s`` state, ``a`` attributes); ``c``:
        entity_id -> diff (``+`` changed state/attributes, ``-`` removed attribute
        keys); ``r``: removed entity_ids.
        """
        touched: set[str] = set()
        if self._awaiting_snapshot:
            self._awaiting_snapshot = False
            self._states.clear()
            touched.update(self.entity_ids)  # entities absent from it don't exist
            self._live = True
            self._lost_at = None
        for entity_id, full in (event.get("a") or {}).items():
            self._states[entity_id] = {
                "state": full.get("s"),
                "attributes": dict(full.get("a") or {}),
            }
            touched.add(entity_id)
        for entity_id, diff in (event.get("c") or {}).items():
            current = self._states.get(entity_id)
            if current is None:
                continue
            added = diff.get("+") or {}
            if "s" in added:
                current["state"] = added["s"]
            current["attributes"].update(added.get("a") or {})
            for key in (diff.get("-") or {}).get("a") or ():
                current["attributes"].pop(key, None)
            touched.add(entity_id)
        for entity_id in event.get("r") or ():
            self._states.pop(entity_id, None)
            touched.add(entity_id)
        self._refresh(touched)

    def _refresh(self, entity_ids: set[str]) -> None:
        for entity_id in entity_ids & set(self.entity_ids):
            self._report(
                entity_id, "" if entity_id in self._states else "entity not found in Home Assistant"
            )
        for idx, b in enumerate(self._bindings):
            if b.entity_id not in entity_ids:
                continue
            state = self._states.get(b.entity_id)
            if state is None:
                self._cache.pop(idx, None)
                continue
            key = f"{b.name} ({b.entity_id})"
            try:
                lpp_type, value = extract_value(state, b.lpp_type, b.attribute, b.unit)
                encode_item(b.channel, lpp_type, value)  # must be encodable
            except (ValueUnavailable, CayenneLPPError) as exc:
                self._cache.pop(idx, None)
                self._report(key, f"unavailable: {exc}")
                continue
            self._cache[idx] = (lpp_type, value)
            self._report(key, "")

    # -------------------------------------------------------------- connection
    async def run(self, stop: asyncio.Event) -> None:
        """Stay subscribed until ``stop`` is set, reconnecting with backoff."""
        attempt = 0
        while not stop.is_set():
            subscribed = False
            try:
                subscribed = await self._serve(stop)
            except _ConnectionLost as lost:
                subscribed = True
                self._report("connection", f"connection lost: {_describe(lost.cause)}")
            except Exception as exc:  # noqa: BLE001 - any failure to connect is retried
                # hass-client/aiohttp raise more than their own error types here
                # (e.g. WSMessageTypeError, a TypeError, when HA closes mid-handshake).
                if isinstance(exc, TimeoutError):
                    detail = f"no answer within {self.config.timeout_seconds:g}s"
                else:
                    detail = _describe(exc)
                self._report("connection", f"cannot connect: {detail}")
            if stop.is_set():
                break
            if subscribed:
                attempt = 0  # it was up: retry quickly
            delay = self._reconnect_delays[min(attempt, len(self._reconnect_delays) - 1)]
            attempt += 1
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except TimeoutError:
                pass

    async def _serve(self, stop: asyncio.Event) -> bool:
        """One connection: authenticate, subscribe, then wait for loss or stop.

        Returns True once stopped; raises on connect failure, or
        :class:`_ConnectionLost` if an established subscription drops.
        """
        async with aiohttp.ClientSession() as http:
            client = HomeAssistantClient(
                websocket_url(self.config.url), self.config.token, aiohttp_session=http
            )
            listener: asyncio.Task[None] | None = None
            try:
                async with asyncio.timeout(self.config.timeout_seconds):
                    await client.connect()
                    listener = asyncio.create_task(client.start_listening())
                    self.on_connected()
                    try:
                        await client.subscribe_entities(self.on_event, self.entity_ids)
                    except asyncio.CancelledError:
                        # hass-client cancels pending commands when the socket
                        # closes; only our own cancellation (stop, timeout) is real.
                        if asyncio.current_task().cancelling():
                            raise
                        raise ConnectionFailed(message="closed while subscribing") from None
                self._report("connection", "")
                logger.info(
                    "home assistant: subscribed to %d entities at %s",
                    len(self.entity_ids),
                    self.config.url,
                )
                stopped = asyncio.create_task(stop.wait())
                try:
                    await asyncio.wait({listener, stopped}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    stopped.cancel()
                if stop.is_set():
                    return True
                cause = listener.exception() or ConnectionFailed(message="closed by server")
                raise _ConnectionLost(cause)
            finally:
                self.on_disconnected()
                await client.disconnect()
                if listener is not None and listener.done() and not listener.cancelled():
                    listener.exception()  # mark retrieved; reported by run()

    def _report(self, key: str, problem: str) -> None:
        """Log only on state changes so a down HA doesn't flood the log."""
        previous = self._status.get(key)
        if problem == previous:
            return
        self._status[key] = problem
        if problem:
            logger.warning("home assistant: %s: %s", key, problem)
        elif previous:
            logger.info("home assistant: %s: recovered", key)
