"""Config loading precedence and validation."""

from pathlib import Path

import pytest
import yaml

from meshcore_ha_sensor.config import DEFAULTS, CompanionConfig, ConfigError, Settings

RANDOM_ITEM = {"name": "r", "lpp_type": "temperature", "min": 0, "max": 1}
# The smallest valid config: a companion to talk through and one item to report.
MINIMAL = {"companion": {"host": "127.0.0.1"}, "items": [RANDOM_ITEM]}
MINIMAL_YAML = "companion: {host: 127.0.0.1}\nitems: [{name: r, lpp_type: temperature}]\n"


def _load(**config) -> Settings:
    return Settings.load({**MINIMAL, **config})


def test_defaults_apply_to_a_minimal_config():
    s = Settings.load(MINIMAL)
    assert s.node_name == "ha-sensor"
    assert s.telemetry_permissions == 7
    assert s.companion == CompanionConfig(host="127.0.0.1", port=5000)  # stock firmware port
    assert s.data_dir is None


@pytest.mark.parametrize(
    "missing",
    [
        {"companion": {}},  # no host
        {"companion": {"host": "  "}},
        {"items": []},  # nothing to report
    ],
)
def test_companion_host_and_items_are_required(missing):
    with pytest.raises(ConfigError):
        Settings.load({**MINIMAL, **missing})


@pytest.mark.parametrize("port", [0, 70000, True, "x"])
def test_bad_companion_port_rejected(port):
    with pytest.raises(ConfigError):
        _load(companion={"host": "h", "port": port})


@pytest.mark.parametrize(
    "value",
    [
        "ab" * 32,  # a single key, not a list
        ["ab" * 31],  # too short
        ["zz" * 32],  # not hex
        [12345],  # unquoted number
    ],
)
def test_bad_allowed_requesters_rejected(value):
    with pytest.raises(ConfigError, match="allowed_requesters"):
        _load(allowed_requesters=value)


def test_allowed_requesters_parsed_and_deduplicated():
    key = "Ab" * 32
    assert _load(allowed_requesters=[key, key.lower()]).allowed_requesters == (
        bytes.fromhex(key),
    )


@pytest.mark.parametrize("value", [3, -1, True, "1", 1.5])
def test_bad_path_hash_mode_rejected(value):
    with pytest.raises(ConfigError, match="path_hash_mode"):
        _load(path_hash_mode=value)


def test_path_hash_mode_from_env_overrides_file(monkeypatch):
    monkeypatch.setenv("PATH_HASH_MODE", "2")
    assert _load(path_hash_mode=1).path_hash_mode == 2



@pytest.mark.parametrize(
    ("config", "key"),
    [
        ({"transport": {"mode": "none"}}, "transport"),  # pre-0.5 block
        ({"poll_interval_seconds": 10}, "poll_interval_seconds"),  # removed
        ({"companion": {"host": "h", "prot": 5000}}, "prot"),
        ({"home_assistant": {"max_age": 60}}, "max_age"),
        ({"items": [{**RANDOM_ITEM, "chanel": 3}]}, "chanel"),
    ],
)
def test_unknown_keys_rejected(config, key):
    with pytest.raises(ConfigError, match=key):
        _load(**config)


def test_config_file_and_env_precedence(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text(
        MINIMAL_YAML + "node_name: from-file\nlatitude: 51.5\nlongitude: -0.1\n", encoding="utf-8"
    )
    monkeypatch.setenv("NODE_NAME", "from-env")  # env overrides file
    monkeypatch.setenv("LONGITUDE", "-0.2")
    s = Settings.from_file(path)
    assert s.node_name == "from-env"
    assert s.location == (51.5, -0.2)


def test_data_dir_resolves_against_config_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path.parent)  # must not resolve against the cwd
    path = tmp_path / "config.yaml"
    path.write_text(MINIMAL_YAML, encoding="utf-8")
    assert Settings.from_file(path).data_dir == tmp_path.resolve()
    path.write_text(MINIMAL_YAML + "data_dir: state\n", encoding="utf-8")
    assert Settings.from_file(path).data_dir == tmp_path.resolve() / "state"
    path.write_text(MINIMAL_YAML + f"data_dir: {tmp_path / 'abs'}\n", encoding="utf-8")
    assert Settings.from_file(path).data_dir == tmp_path / "abs"


@pytest.mark.parametrize("content", ["- a\n- b\n", "node_name: [unclosed\n"])
def test_bad_config_file_rejected(tmp_path, content):
    path = tmp_path / "config.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        Settings.from_file(path)


def test_missing_config_file_rejected(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        Settings.from_file(tmp_path / "nope.yaml")


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf")])
def test_bad_durations_rejected(value):
    with pytest.raises(ConfigError):
        _load(advert_interval_seconds=value)
    for key in ("max_age_seconds", "timeout_seconds"):
        with pytest.raises(ConfigError):
            _load(items=[HA_ITEM], home_assistant={**HA_BLOCK, key: value})


def test_nan_duration_from_env_rejected(monkeypatch):
    monkeypatch.setenv("ADVERT_INTERVAL_SECONDS", "nan")
    with pytest.raises(ConfigError):
        _load()


def test_item_without_lpp_type_rejected():
    with pytest.raises(ConfigError):
        _load(items=[{"name": "bad"}])


@pytest.mark.parametrize(
    "bad",
    [
        {**RANDOM_ITEM, "min": "abc"},
        {**RANDOM_ITEM, "min": None},
        {**RANDOM_ITEM, "max": float("nan")},
        {**RANDOM_ITEM, "max": float("inf")},
        {**RANDOM_ITEM, "min": True},
        {**RANDOM_ITEM, "lpp_type": ["temperature"]},  # not a string
    ],
)
def test_bad_random_item_rejected(bad):
    with pytest.raises(ConfigError):
        _load(items=[bad])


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
        _load(**bad)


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
    assert _load(**given).location == expected


def test_identity_key_must_be_valid_hex_seed():
    with pytest.raises(ConfigError):
        _load(identity_key="zzzz")  # not hex
    with pytest.raises(ConfigError):
        _load(identity_key="abcd")  # valid hex but wrong length
    # empty is fine (auto-generate); a 64-hex seed is accepted
    assert _load(identity_key="").identity_key == ""
    assert len(_load(identity_key="00" * 32).identity_key) == 64


def test_example_config_is_valid_and_matches_defaults():
    # The shipped example documents the defaults; they must not drift.
    path = Path(__file__).resolve().parents[1] / "config.example.yaml"
    s = Settings.from_file(path)
    assert s.items
    example = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert example["companion"]["port"] == DEFAULTS["companion"]["port"]
    assert example["home_assistant"] == DEFAULTS["home_assistant"]


HA_ITEM = {
    "name": "t",
    "lpp_type": "temperature",
    "source": "home_assistant",
    "entity_id": "sensor.outside",
}
HA_BLOCK = {"url": "http://ha.local:8123", "token": "secret"}


def test_home_assistant_items_need_url_and_token():
    with pytest.raises(ConfigError, match="url"):
        _load(items=[HA_ITEM])
    with pytest.raises(ConfigError, match="token"):
        _load(items=[HA_ITEM], home_assistant={"url": HA_BLOCK["url"]})
    # Random-only configs don't need Home Assistant at all.
    _load(items=[RANDOM_ITEM])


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
        _load(items=[bad], home_assistant=HA_BLOCK)


def test_partial_home_assistant_block_merges_defaults_and_env_overrides(monkeypatch):
    monkeypatch.setenv("HOME_ASSISTANT_TOKEN", "from-env")
    s = _load(items=[HA_ITEM], home_assistant=HA_BLOCK)
    assert s.home_assistant.url == HA_BLOCK["url"]
    assert s.home_assistant.token == "from-env"
    assert s.home_assistant.max_age_seconds == 600.0  # default kept
