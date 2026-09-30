"""Entrypoint: configuration problems stop the app with exit code 2."""

from openhop_sensor_node import main

COMPANION = "companion: {host: 127.0.0.1}\n"
ITEM = "items:\n  - {name: t, lpp_type: temperature, min: 20, max: 21}\n"


def test_main_exits_2_on_bad_location(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(COMPANION + ITEM + "latitude: 91.0\nlongitude: 0.0\n")
    assert main.main(["--config", str(path)]) == 2  # ConfigError path


def test_main_exits_2_on_out_of_range_item(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        COMPANION + "items:\n  - {name: h, lpp_type: relative_humidity, min: 0, max: 900}\n"
    )
    assert main.main(["-c", str(path)]) == 2  # CayenneLPPError path (caught in main)


def test_main_exits_2_on_non_numeric_random_range(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(COMPANION + "items:\n  - {name: t, lpp_type: temperature, min: abc}\n")
    assert main.main(["-c", str(path)]) == 2  # not an uncaught ValueError traceback


def test_main_exits_2_on_missing_config(tmp_path):
    assert main.main(["--config", str(tmp_path / "missing.yaml")]) == 2
