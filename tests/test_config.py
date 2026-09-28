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
    cfg = {"node_name": "from-file", "battery_voltage": 3.9, "items": []}
    (tmp_path / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setenv("OPENHOP_PLUGIN_DATA", str(tmp_path))
    monkeypatch.setenv("NODE_NAME", "from-env")  # env overrides file
    s = Settings.load()
    assert s.node_name == "from-env"
    assert s.battery_voltage == pytest.approx(3.9)


def test_invalid_poll_interval_rejected():
    with pytest.raises(ConfigError):
        Settings.load({"poll_interval_seconds": 0})


def test_item_without_lpp_type_rejected():
    with pytest.raises(ConfigError):
        Settings.load({"items": [{"name": "bad"}]})


def test_battery_voltage_out_of_range_rejected():
    # voltage is u16 * 0.01 -> max 655.35 V; 99999 overflows and must be caught
    # as a ConfigError (not deferred to the first telemetry sample).
    with pytest.raises(ConfigError):
        Settings.load({"battery_voltage": 99999.0})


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

    # Built-in transport block must match the shipped JSON exactly (item list may
    # differ: DEFAULTS ships empty, config.default.json ships examples).
    assert DEFAULTS["transport"] == default_json["transport"]
    assert "modem_host" not in DEFAULTS["transport"]  # no stale keys
