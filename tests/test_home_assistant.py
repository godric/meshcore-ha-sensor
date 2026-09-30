"""Home Assistant value source: WebSocket feed, unit conversion, staleness, node use.

Connection behaviour runs against a local aiohttp server speaking HA's WebSocket
API (auth handshake, ``subscribe_entities`` snapshot + pushed compressed diffs).
Value handling is driven with the same compressed events directly.
"""

import asyncio
import contextlib

import pytest
from aiohttp import web

from openhop_sensor_node import cayenne_lpp as lpp
from openhop_sensor_node.config import Settings
from openhop_sensor_node.home_assistant import HomeAssistantConfig, HomeAssistantSource
from openhop_sensor_node.node import SensorNode

TOKEN = "test-token"
HA_VERSION = "2026.9.4"


def compressed(state, unit: str | None = None, **attributes) -> dict:
    """An entity in HA's compressed state format (``subscribe_entities``)."""
    if unit is not None:
        attributes["unit_of_measurement"] = unit
    return {"s": state, "a": attributes}


class FakeHA:
    """HA's WebSocket API: auth, ``subscribe_entities`` snapshot, pushed events.

    ``fault`` makes every connection misbehave: ``"close_on_subscribe"`` closes
    the socket when the subscription is requested (HA restarting mid-setup),
    ``"close_before_auth"`` closes it before the auth handshake.
    """

    def __init__(self) -> None:
        self.states: dict[str, dict] = {}
        self.token = TOKEN
        self.fault: str | None = None
        self.connections = 0
        self.auth_attempts = 0
        self._subs: list[tuple[web.WebSocketResponse, int, list[str]]] = []

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/api/websocket", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        self.url = f"http://127.0.0.1:{self._runner.addresses[0][1]}"

    async def close(self) -> None:
        await self._runner.cleanup()

    async def _handle(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.connections += 1
        if self.fault == "close_before_auth":
            await ws.close()
            return ws
        await ws.send_json({"type": "auth_required", "ha_version": HA_VERSION})
        auth = await ws.receive_json()
        self.auth_attempts += 1
        if auth.get("access_token") != self.token:
            await ws.send_json({"type": "auth_invalid", "message": "Invalid access token"})
            await ws.close()
            return ws
        await ws.send_json({"type": "auth_ok", "ha_version": HA_VERSION})
        try:
            async for msg in ws:
                cmd = msg.json()
                if self.fault == "close_on_subscribe" and cmd["type"] == "subscribe_entities":
                    await ws.close()
                    break
                await ws.send_json(
                    {"id": cmd["id"], "type": "result", "success": True, "result": None}
                )
                if cmd["type"] == "subscribe_entities":
                    ids = cmd["entity_ids"]
                    self._subs.append((ws, cmd["id"], ids))
                    snapshot = {e: self.states[e] for e in ids if e in self.states}
                    await ws.send_json({"id": cmd["id"], "type": "event", "event": {"a": snapshot}})
        finally:
            self._subs = [s for s in self._subs if s[0] is not ws]
        return ws

    async def push(self, event: dict) -> None:
        """Send ``event`` to every subscription, filtered to its entities."""
        for ws, sub_id, ids in list(self._subs):
            filtered = {}
            for kind, entries in event.items():
                if kind == "r":
                    selected = [e for e in entries if e in ids]
                else:
                    selected = {e: v for e, v in entries.items() if e in ids}
                if selected:
                    filtered[kind] = selected
            if filtered:
                await ws.send_json({"id": sub_id, "type": "event", "event": filtered})

    async def set(self, entity_id: str, state, unit: str | None = None, **attributes) -> None:
        """Set an entity's state and push it like HA does (add, or diff)."""
        full = compressed(state, unit, **attributes)
        existed = entity_id in self.states
        self.states[entity_id] = full
        if existed:
            await self.push({"c": {entity_id: {"+": full}}})
        else:
            await self.push({"a": {entity_id: full}})

    async def drop(self) -> None:
        """Close every open connection (HA restarting)."""
        for ws, _, _ in list(self._subs):
            await ws.close()


@pytest.fixture
async def ha():
    fake = FakeHA()
    await fake.start()
    yield fake
    await fake.close()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _config(url: str = "http://ha.invalid:8123", token: str = TOKEN, max_age: float = 60.0):
    return HomeAssistantConfig(url=url, token=token, max_age_seconds=max_age, timeout_seconds=2.0)


def _source(ha: FakeHA, clock=None, token: str = TOKEN, max_age: float = 60.0):
    return HomeAssistantSource(
        _config(ha.url, token, max_age), clock=clock or Clock(), reconnect_delays=(0.01,)
    )


async def until(condition, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


@contextlib.asynccontextmanager
async def running(source: HomeAssistantSource):
    stop = asyncio.Event()
    task = asyncio.create_task(source.run(stop))
    try:
        yield
    finally:
        stop.set()
        await task


def _fed(states: dict[str, dict], **binding):
    """A source bound to one item, fed a live snapshot of ``states`` (no server)."""
    source = HomeAssistantSource(_config(), clock=Clock())
    read = source.bind(name="x", channel=2, **binding)
    source.on_connected()
    source.on_event({"a": states})
    return source, read


# ------------------------------------------------------------------ connection


async def test_states_are_pushed_and_converted_to_lpp_unit(ha):
    await ha.set("sensor.outside", "68", unit="°F")
    await ha.set("sensor.pressure", "29.92", unit="inHg")
    source = _source(ha)
    temp = source.bind(name="t", lpp_type="temperature", channel=2, entity_id="sensor.outside")
    pres = source.bind(
        name="p", lpp_type="barometric_pressure", channel=3, entity_id="sensor.pressure"
    )
    assert temp() is None  # nothing received yet
    async with running(source):
        await until(lambda: temp() is not None)
        assert temp() == ("temperature", pytest.approx(20.0))
        assert pres() == ("barometric_pressure", pytest.approx(1013.2, abs=0.1))

        await ha.set("sensor.outside", "86", unit="°F")  # pushed, not polled
        await until(lambda: temp()[1] == pytest.approx(30.0))


async def test_wrong_token_serves_nothing(ha):
    await ha.set("sensor.outside", "20", unit="°C")
    source = _source(ha, token="wrong")
    temp = source.bind(name="t", lpp_type="temperature", channel=2, entity_id="sensor.outside")
    async with running(source):
        await until(lambda: ha.auth_attempts >= 2)  # rejected, and retried
        assert temp() is None
        assert not source.live


async def test_connection_loss_keeps_last_value_until_max_age(ha):
    clock = Clock()
    await ha.set("sensor.outside", "21.5", unit="°C")
    source = _source(ha, clock=clock, max_age=60.0)
    temp = source.bind(name="t", lpp_type="temperature", channel=2, entity_id="sensor.outside")
    async with running(source):
        await until(lambda: temp() is not None)
        ha.token = "rotated"  # reconnects now fail
        await ha.drop()
        await until(lambda: not source.live)

        clock.now += 30
        assert temp() == ("temperature", pytest.approx(21.5))  # still within max_age
        clock.now += 31  # 61 s since the connection was lost
        assert temp() is None


async def test_reconnect_resumes_with_current_state(ha):
    await ha.set("sensor.outside", "21.5", unit="°C")
    source = _source(ha)
    temp = source.bind(name="t", lpp_type="temperature", channel=2, entity_id="sensor.outside")
    async with running(source):
        await until(lambda: temp() is not None)
        ha.states["sensor.outside"] = compressed("25", unit="°C")  # changed while down
        await ha.drop()
        await until(lambda: temp()[1] == pytest.approx(25.0))
        assert source.live


async def test_connection_closed_while_subscribing_is_retried(ha):
    await ha.set("sensor.outside", "21.5", unit="°C")
    ha.fault = "close_on_subscribe"
    source = _source(ha)
    temp = source.bind(name="t", lpp_type="temperature", channel=2, entity_id="sensor.outside")
    async with running(source):
        await until(lambda: ha.auth_attempts >= 3)  # keeps retrying, doesn't give up
        ha.fault = None
        await until(lambda: temp() is not None)


async def test_unexpected_handshake_failure_is_retried(ha):
    # Closing before auth makes aiohttp raise a TypeError subclass, not a ClientError.
    await ha.set("sensor.outside", "21.5", unit="°C")
    ha.fault = "close_before_auth"
    source = _source(ha)
    temp = source.bind(name="t", lpp_type="temperature", channel=2, entity_id="sensor.outside")
    async with running(source):
        await until(lambda: ha.connections >= 3)  # keeps retrying, doesn't give up
        ha.fault = None
        await until(lambda: temp() is not None)


# -------------------------------------------------------------- state handling


def test_unavailable_state_drops_value_immediately():
    source, read = _fed(
        {"sensor.x": compressed("21.5", unit="°C")}, lpp_type="temperature", entity_id="sensor.x"
    )
    assert read() == ("temperature", pytest.approx(21.5))
    source.on_event({"c": {"sensor.x": {"+": {"s": "unavailable"}}}})
    assert read() is None


def test_attribute_diffs_are_merged():
    lounge = compressed("heat", current_temperature=70.7, hvac_action="heating")
    source, read = _fed(
        {"climate.lounge": lounge},
        lpp_type="temperature",
        entity_id="climate.lounge",
        attribute="current_temperature",
        unit="°F",
    )
    assert read() == ("temperature", pytest.approx(21.5))
    # HA sends only the changed attributes; the others must be kept.
    source.on_event({"c": {"climate.lounge": {"+": {"a": {"hvac_action": "idle"}}}}})
    assert read() == ("temperature", pytest.approx(21.5))
    source.on_event({"c": {"climate.lounge": {"+": {"a": {"current_temperature": 72.5}}}}})
    assert read() == ("temperature", pytest.approx(22.5))
    source.on_event({"c": {"climate.lounge": {"-": {"a": ["current_temperature"]}}}})
    assert read() is None


def test_missing_and_removed_entities_are_unavailable():
    source = HomeAssistantSource(_config(), clock=Clock())
    missing = source.bind(name="m", lpp_type="temperature", channel=2, entity_id="sensor.nope")
    present = source.bind(name="p", lpp_type="temperature", channel=2, entity_id="sensor.x")
    source.on_connected()
    source.on_event({"a": {"sensor.x": compressed("20", unit="°C")}})
    assert missing() is None
    assert present() == ("temperature", pytest.approx(20.0))
    source.on_event({"r": ["sensor.x"]})
    assert present() is None
    source.on_event({"a": {"sensor.x": compressed("19", unit="°C")}})  # re-added
    assert present() == ("temperature", pytest.approx(19.0))


@pytest.mark.parametrize(
    ("lpp_type", "state", "unit"),
    [
        ("temperature", "20", "lx"),  # unit not convertible to °C
        ("relative_humidity", "200", "%"),  # beyond LPP humidity range (127.5 %)
        ("voltage", "-1", "V"),  # voltage is unsigned in LPP
    ],
)
def test_unservable_values_are_unavailable(lpp_type, state, unit):
    _, read = _fed({"sensor.x": compressed(state, unit)}, lpp_type=lpp_type, entity_id="sensor.x")
    assert read() is None


def test_attribute_with_configured_unit():
    _, read = _fed(
        {"climate.lounge": compressed("heat", current_temperature=70.7)},
        lpp_type="temperature",
        entity_id="climate.lounge",
        attribute="current_temperature",
        unit="°F",
    )
    assert read() == ("temperature", pytest.approx(21.5))


@pytest.mark.parametrize(
    ("lpp_type", "state", "unit", "expected"),
    [
        ("luminosity", "1234", "lx", 1234.0),
        ("direction", "270", "°", 270.0),
        ("distance", "150", "cm", 1.5),
        ("distance", "12", "in", 0.3048),
        ("distance", "2", "mi", 3218.688),
        ("analog_input", "12.5", "km/h", 12.5),  # unitless: passed through unconverted
        ("generic_sensor", "42", "anything", 42.0),
    ],
)
def test_unit_conversion_per_type(lpp_type, state, unit, expected):
    _, read = _fed({"sensor.x": compressed(state, unit)}, lpp_type=lpp_type, entity_id="sensor.x")
    assert read() == (lpp_type, pytest.approx(expected))


@pytest.mark.parametrize(
    ("device_class", "state", "unit", "expected"),
    [
        ("illuminance", "300", "lx", ("luminosity", 300.0)),
        ("wind_direction", "90", "°", ("direction", 90.0)),
        ("precipitation", "25.4", "mm", ("distance", 0.0254)),
        ("humidity", "55", "%", ("relative_humidity", 55.0)),
        ("temperature", "293.15", "K", ("temperature", 20.0)),
    ],
)
def test_lpp_type_inferred_from_device_class(device_class, state, unit, expected):
    _, read = _fed(
        {"sensor.x": compressed(state, unit, device_class=device_class)},
        lpp_type=None,
        entity_id="sensor.x",
    )
    assert read() == (expected[0], pytest.approx(expected[1]))


@pytest.mark.parametrize(
    ("device_class", "state", "unit", "expected"),
    [
        ("wind_speed", "12.34", "km/h", ("analog_input", 12.34)),  # sent unconverted
        (None, "3.2", "UV index", ("analog_input", 3.2)),
        ("irradiance", "812.6", "W/m²", ("generic_sensor", 812.6)),  # beyond ±327.67
    ],
)
def test_uninferable_device_class_falls_back_to_unitless_type(device_class, state, unit, expected):
    attrs = {"device_class": device_class} if device_class else {}
    _, read = _fed(
        {"sensor.x": compressed(state, unit, **attrs)}, lpp_type=None, entity_id="sensor.x"
    )
    assert read() == (expected[0], pytest.approx(expected[1]))


def test_fallback_out_of_every_unitless_range_is_unavailable():
    # Below analog_input's range, and generic_sensor is unsigned.
    _, read = _fed({"sensor.x": compressed("-500", "dB")}, lpp_type=None, entity_id="sensor.x")
    assert read() is None


# ------------------------------------------------------------------------ node


async def _decoded_when(node: SensorNode, condition) -> list[dict]:
    decoded: list[dict] = []

    def ready() -> bool:
        nonlocal decoded
        decoded = lpp.decode(node.telemetry_lpp(0x07))
        return condition(decoded)

    await until(ready)
    return decoded


async def test_node_reports_a_crashed_feed_and_still_stops_cleanly(caplog):
    class Crashing(HomeAssistantSource):
        async def run(self, stop):
            raise RuntimeError("boom")

    settings = Settings.load(
        {
            "companion": {"host": "127.0.0.1"},
            "home_assistant": {"url": "http://ha.invalid:8123", "token": TOKEN},
            "items": [{"name": "t", "source": "home_assistant", "entity_id": "sensor.t"}],
        }
    )
    node = SensorNode(settings, ha_source=Crashing(settings.home_assistant))
    await node.start()
    await until(lambda: "feed crashed" in caplog.text)
    await node.stop()  # must not re-raise the crash at shutdown



async def test_node_serves_ha_values_and_omits_missing_items(ha):
    await ha.set("sensor.outside", "19.3", unit="°C")
    settings = Settings.load(
        {
            "companion": {"host": "127.0.0.1"},
            "home_assistant": {"url": ha.url, "token": TOKEN},
            "items": [
                {
                    "name": "outside",
                    "lpp_type": "temperature",
                    "source": "home_assistant",
                    "entity_id": "sensor.outside",
                },
                {
                    "name": "missing",
                    "lpp_type": "relative_humidity",
                    "channel": 3,
                    "source": "home_assistant",
                    "entity_id": "sensor.nope",
                },
                {"name": "rand", "lpp_type": "voltage", "channel": 4, "min": 3.0, "max": 3.0},
            ],
        }
    )
    node = SensorNode(settings)
    await node.start()
    try:
        decoded = await _decoded_when(node, lambda d: any(e["channel"] == 2 for e in d))
    finally:
        await node.stop()

    # No location configured -> no ch1; ch3 (unknown entity) omitted; ch4 keeps its channel.
    assert [(d["channel"], d["type"]) for d in decoded] == [
        (2, "temperature"),
        (4, "voltage"),
    ]
    assert decoded[0]["value"] == pytest.approx(19.3, abs=0.1)


async def test_node_serves_device_class_inferred_items(ha):
    await ha.set("sensor.lux", "812", unit="lx", device_class="illuminance")
    await ha.set("sensor.rain", "3", unit="mm", device_class="precipitation")
    await ha.set("sensor.wind", "12.4", unit="km/h", device_class="wind_speed")
    await ha.set("sensor.uv", "3.1", unit="UV index")
    settings = Settings.load(
        {
            "companion": {"host": "127.0.0.1"},
            "home_assistant": {"url": ha.url, "token": TOKEN},
            "items": [
                {"name": "lux", "source": "home_assistant", "entity_id": "sensor.lux"},
                {"name": "rain", "source": "home_assistant", "entity_id": "sensor.rain"},
                # No LPP type: both fall back to analog_input, both sent on ch2.
                {"name": "wind", "source": "home_assistant", "entity_id": "sensor.wind"},
                {"name": "uv", "source": "home_assistant", "entity_id": "sensor.uv"},
            ],
        }
    )
    node = SensorNode(settings)
    await node.start()
    try:
        decoded = await _decoded_when(node, lambda d: len(d) == 4)
    finally:
        await node.stop()

    # All inferred/fallback readings bundled on the default ch2, in config order.
    assert [(d["channel"], d["type"], d["value"]) for d in decoded] == [
        (2, "luminosity", 812),
        (2, "distance", pytest.approx(0.003)),
        (2, "analog_input", pytest.approx(12.4)),
        (2, "analog_input", pytest.approx(3.1)),
    ]
