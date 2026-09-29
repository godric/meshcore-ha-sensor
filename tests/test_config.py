"""Config loading precedence and validation."""

import json
from pathlib import Path

import pytest

from openhop_sensor_node.config import ConfigError, Settings


def test_defaults_apply_when_empty():
    s = Settings.load({})
    assert s.node_name == "openhop-sensor"
    assert s.telemetry_permissions == 7
    assert s.items == []


def test_config_file_and_env_precedence(tmp_path, monkeypatch):
    cfg = {"node_name": "from-file", "latitude": 51.5, "longitude": -0.1, "items": []}
    (tmp_path / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setenv("OPENHOP_PLUGIN_DATA", str(tmp_path))
    monkeypatch.setenv("NODE_NAME", "from-env")  # env overrides file
    monkeypatch.setenv("LONGITUDE", "-0.2")
    s = Settings.load()
    assert s.node_name == "from-env"
    assert s.location == (51.5, -0.2)


def test_invalid_poll_interval_rejected():
    with pytest.raises(ConfigError):
        Settings.load({"poll_interval_seconds": 0})


def test_item_without_lpp_type_rejected():
    with pytest.raises(ConfigError):
        Settings.load({"items": [{"name": "bad"}]})


@pytest.mark.parametrize(
    "bad",
    [
        {"latitude": 51.5},  # longitude missing
        {"latitude": 51.5, "longitude": None},
        {"latitude": 90.5, "longitude": 0.0},
        {"latitude": 0.0, "longitude": -180.5},
        {"latitude": True, "longitude": 0.0},
        {"latitude": "north", "longitude": 0.0},
    ],
)
def test_bad_location_rejected(bad):
    with pytest.raises(ConfigError):
        Settings.load(bad)


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ({}, None),  # shipped default: null
        ({"latitude": 0.0, "longitude": 0.0}, None),  # legacy default, not Null Island
        ({"latitude": 0.0, "longitude": 10.0}, (0.0, 10.0)),  # on the equator is real
        ({"latitude": "51.5", "longitude": "-0.1"}, (51.5, -0.1)),
    ],
)
def test_location(given, expected):
    assert Settings.load(given).location == expected


def test_identity_key_must_be_valid_hex_seed():
    with pytest.raises(ConfigError):
        Settings.load({"identity_key": "zzzz"})  # not hex
    with pytest.raises(ConfigError):
        Settings.load({"identity_key": "abcd"})  # valid hex but wrong length
    # empty is fine (auto-generate); a 64-hex seed is accepted
    assert Settings.load({"identity_key": ""}).identity_key == ""
    assert len(Settings.load({"identity_key": "00" * 32}).identity_key) == 64


def test_shipped_defaults_are_consistent():
    # Manifest defaults, config.default.json, and DEFAULTS must not drift.
    root = Path(__file__).resolve().parents[1]
    manifest = json.loads((root / "openhop-plugin.json").read_text())["config"]["defaults"]
    default_json = json.loads((root / "config.default.json").read_text())
    assert manifest == default_json
    from openhop_sensor_node.config import DEFAULTS

    # Built-in transport/home_assistant blocks must match the shipped JSON exactly
    # (item list may differ: DEFAULTS ships empty, config.default.json ships examples).
    assert DEFAULTS["transport"] == default_json["transport"]
    assert DEFAULTS["home_assistant"] == default_json["home_assistant"]
    assert "modem_host" not in DEFAULTS["transport"]  # no stale keys


HA_ITEM = {
    "name": "t",
    "lpp_type": "temperature",
    "source": "home_assistant",
    "entity_id": "sensor.outside",
}
HA_BLOCK = {"url": "http://ha.local:8123", "token": "secret"}


def test_home_assistant_items_need_url_and_token():
    with pytest.raises(ConfigError, match="url"):
        Settings.load({"items": [HA_ITEM]})
    with pytest.raises(ConfigError, match="token"):
        Settings.load({"items": [HA_ITEM], "home_assistant": {"url": HA_BLOCK["url"]}})
    # Random-only configs don't need Home Assistant at all.
    Settings.load({"items": [{"name": "r", "lpp_type": "temperature", "min": 0, "max": 1}]})


@pytest.mark.parametrize(
    "bad",
    [
        {**HA_ITEM, "entity_id": ""},
        {**HA_ITEM, "entity_id": "outside"},  # no domain
        {**HA_ITEM, "source": "mqtt"},
        {**HA_ITEM, "unit": "lx"},  # not convertible to °C
        {**HA_ITEM, "lpp_type": "nope"},
        {k: v for k, v in HA_ITEM.items() if k != "lpp_type"} | {"attribute": "temp"},
        {**HA_ITEM, "channel": 1},  # reserved for self telemetry
    ],
)
def test_bad_home_assistant_item_rejected(bad):
    with pytest.raises(ConfigError):
        Settings.load({"items": [bad], "home_assistant": HA_BLOCK})


def test_partial_home_assistant_block_merges_defaults_and_env_overrides(monkeypatch):
    monkeypatch.setenv("HOME_ASSISTANT_TOKEN", "from-env")
    s = Settings.load({"items": [HA_ITEM], "home_assistant": HA_BLOCK})
    assert s.home_assistant.url == HA_BLOCK["url"]
    assert s.home_assistant.token == "from-env"
    assert s.home_assistant.poll_interval_seconds == 30.0  # default kept
