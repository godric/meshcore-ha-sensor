"""Home Assistant value source: REST fetch, unit conversion, cache/staleness, node use.

Uses a real local HTTP server standing in for HA's ``/api/states/<entity_id>``.
"""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from openhop_sensor_node import cayenne_lpp as lpp
from openhop_sensor_node.config import Settings
from openhop_sensor_node.home_assistant import HomeAssistantConfig, HomeAssistantPoller
from openhop_sensor_node.node import SensorNode
from openhop_sensor_node.transport import LoopbackTransport

TOKEN = "test-token"


class FakeHA:
    """Serves ``states[entity_id]``; ``status`` forces an HTTP error code."""

    def __init__(self) -> None:
        self.states: dict[str, dict] = {}
        self.status: int | None = None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                entity_id = self.path.removeprefix("/api/states/")
                if fake.status or self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    self.send_response(fake.status or 401)
                    self.end_headers()
                    return
                if entity_id not in fake.states:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps(fake.states[entity_id]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()

    def set(self, entity_id: str, state, unit: str | None = None, **attributes) -> None:
        if unit is not None:
            attributes["unit_of_measurement"] = unit
        self.states[entity_id] = {"entity_id": entity_id, "state": state, "attributes": attributes}


@pytest.fixture
def ha():
    fake = FakeHA()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _poller(ha, clock=None, token=TOKEN, max_age=60.0):
    cfg = HomeAssistantConfig(
        url=ha.url,
        token=token,
        poll_interval_seconds=0.01,
        max_age_seconds=max_age,
        timeout_seconds=2.0,
    )
    return HomeAssistantPoller(cfg, clock=clock or Clock())


def test_state_is_fetched_with_token_and_converted_to_lpp_unit(ha):
    ha.set("sensor.outside", "68", unit="°F")
    ha.set("sensor.pressure", "29.92", unit="inHg")
    poller = _poller(ha)
    temp = poller.bind(name="t", lpp_type="temperature", channel=2, entity_id="sensor.outside")
    pres = poller.bind(
        name="p", lpp_type="barometric_pressure", channel=3, entity_id="sensor.pressure"
    )
    assert temp() is None  # nothing fetched yet
    poller.poll_once()
    assert temp() == ("temperature", pytest.approx(20.0))
    assert pres() == ("barometric_pressure", pytest.approx(1013.2, abs=0.1))


def test_wrong_token_serves_nothing(ha):
    ha.set("sensor.outside", "20", unit="°C")
    poller = _poller(ha, token="wrong")
    temp = poller.bind(name="t", lpp_type="temperature", channel=2, entity_id="sensor.outside")
    poller.poll_once()
    assert temp() is None


def test_fetch_failure_keeps_last_value_until_max_age(ha):
    clock = Clock()
    ha.set("sensor.outside", "21.5", unit="°C")
    poller = _poller(ha, clock=clock, max_age=60.0)
    temp = poller.bind(name="t", lpp_type="temperature", channel=2, entity_id="sensor.outside")
    poller.poll_once()

    ha.status = 500  # HA down / erroring
    clock.now += 30
    poller.poll_once()
    assert temp() == ("temperature", pytest.approx(21.5))  # still fresh enough

    clock.now += 31  # 61 s since the last good fetch
    assert temp() is None


def test_unavailable_state_drops_value_immediately(ha):
    ha.set("sensor.outside", "21.5", unit="°C")
    poller = _poller(ha)
    temp = poller.bind(name="t", lpp_type="temperature", channel=2, entity_id="sensor.outside")
    poller.poll_once()
    ha.set("sensor.outside", "unavailable", unit="°C")
    poller.poll_once()
    assert temp() is None


@pytest.mark.parametrize(
    ("lpp_type", "state", "unit"),
    [
        ("temperature", "20", "lx"),  # unit not convertible to °C
        ("relative_humidity", "200", "%"),  # beyond LPP humidity range (127.5 %)
        ("voltage", "-1", "V"),  # voltage is unsigned in LPP
    ],
)
def test_unservable_values_are_unavailable(ha, lpp_type, state, unit):
    ha.set("sensor.x", state, unit=unit)
    poller = _poller(ha)
    read = poller.bind(name="x", lpp_type=lpp_type, channel=2, entity_id="sensor.x")
    poller.poll_once()
    assert read() is None


def test_attribute_with_configured_unit(ha):
    ha.set("climate.lounge", "heat", current_temperature=70.7)
    poller = _poller(ha)
    read = poller.bind(
        name="lounge",
        lpp_type="temperature",
        channel=2,
        entity_id="climate.lounge",
        attribute="current_temperature",
        unit="°F",
    )
    poller.poll_once()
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
def test_unit_conversion_per_type(ha, lpp_type, state, unit, expected):
    ha.set("sensor.x", state, unit=unit)
    poller = _poller(ha)
    read = poller.bind(name="x", lpp_type=lpp_type, channel=2, entity_id="sensor.x")
    poller.poll_once()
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
def test_lpp_type_inferred_from_device_class(ha, device_class, state, unit, expected):
    ha.set("sensor.x", state, unit=unit, device_class=device_class)
    poller = _poller(ha)
    read = poller.bind(name="x", lpp_type=None, channel=2, entity_id="sensor.x")
    poller.poll_once()
    assert read() == (expected[0], pytest.approx(expected[1]))


@pytest.mark.parametrize(
    ("device_class", "state", "unit", "expected"),
    [
        ("wind_speed", "12.34", "km/h", ("analog_input", 12.34)),  # sent unconverted
        (None, "3.2", "UV index", ("analog_input", 3.2)),
        ("irradiance", "812.6", "W/m²", ("generic_sensor", 812.6)),  # beyond ±327.67
    ],
)
def test_uninferable_device_class_falls_back_to_unitless_type(
    ha, device_class, state, unit, expected
):
    attrs = {"device_class": device_class} if device_class else {}
    ha.set("sensor.x", state, unit=unit, **attrs)
    poller = _poller(ha)
    read = poller.bind(name="x", lpp_type=None, channel=2, entity_id="sensor.x")
    poller.poll_once()
    assert read() == (expected[0], pytest.approx(expected[1]))


def test_fallback_out_of_every_unitless_range_is_unavailable(ha):
    ha.set("sensor.x", "-500", unit="dB")  # below analog_input, and generic is unsigned
    poller = _poller(ha)
    read = poller.bind(name="x", lpp_type=None, channel=2, entity_id="sensor.x")
    poller.poll_once()
    assert read() is None


async def test_node_serves_ha_values_and_omits_missing_items(ha):
    ha.set("sensor.outside", "19.3", unit="°C")
    settings = Settings.load(
        {
            "home_assistant": {"url": ha.url, "token": TOKEN, "poll_interval_seconds": 0.01},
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
    node = SensorNode(settings, LoopbackTransport())
    await node.start()
    try:
        for _ in range(200):  # background poller fills the cache
            decoded = lpp.decode(node.telemetry_lpp(0x07))
            if any(d["channel"] == 2 for d in decoded):
                break
            await asyncio.sleep(0.01)
    finally:
        await node.stop()

    # No location configured -> no ch1; ch3 (404 entity) omitted; ch4 keeps its channel.
    assert [(d["channel"], d["type"]) for d in decoded] == [
        (2, "temperature"),
        (4, "voltage"),
    ]
    assert decoded[0]["value"] == pytest.approx(19.3, abs=0.1)


async def test_node_serves_device_class_inferred_items(ha):
    ha.set("sensor.lux", "812", unit="lx", device_class="illuminance")
    ha.set("sensor.rain", "3", unit="mm", device_class="precipitation")
    ha.set("sensor.wind", "12.4", unit="km/h", device_class="wind_speed")
    ha.set("sensor.uv", "3.1", unit="UV index")
    settings = Settings.load(
        {
            "home_assistant": {"url": ha.url, "token": TOKEN, "poll_interval_seconds": 0.01},
            "items": [
                {"name": "lux", "source": "home_assistant", "entity_id": "sensor.lux"},
                {"name": "rain", "source": "home_assistant", "entity_id": "sensor.rain"},
                # No LPP type: both fall back to analog_input, both sent on ch2.
                {"name": "wind", "source": "home_assistant", "entity_id": "sensor.wind"},
                {"name": "uv", "source": "home_assistant", "entity_id": "sensor.uv"},
            ],
        }
    )
    node = SensorNode(settings, LoopbackTransport())
    await node.start()
    try:
        for _ in range(200):
            decoded = lpp.decode(node.telemetry_lpp(0x07))
            if len(decoded) == 4:
                break
            await asyncio.sleep(0.01)
    finally:
        await node.stop()

    # All inferred/fallback readings bundled on the default ch2, in config order.
    assert [(d["channel"], d["type"], d["value"]) for d in decoded] == [
        (2, "luminosity", 812),
        (2, "distance", pytest.approx(0.003)),
        (2, "analog_input", pytest.approx(12.4)),
        (2, "analog_input", pytest.approx(3.1)),
    ]
