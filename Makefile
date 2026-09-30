# MeshCore HA Sensor — dev tasks.
#
#   make venv          create .venv and install the app + dev deps (editable)
#   make test          run the unit tests
#   make lint          ruff check
#   make smoke         print the telemetry config.example.yaml would serve, no radio
#   make run           run the node with ./config.yaml (CONFIG=path to override)
#   make docker        build the Docker image meshcore-ha-sensor
#   make research      (re)clone protocol ground-truth into .research/

PY ?= python3
VENV ?= .venv
BIN := $(VENV)/bin
CONFIG ?= config.yaml

.PHONY: venv test lint smoke run docker research clean

venv:
	$(PY) -m venv $(VENV)
	$(BIN)/pip install -U pip
	$(BIN)/pip install -e ".[dev]"

test: venv
	$(BIN)/pytest

lint: venv
	$(BIN)/ruff check meshcore_ha_sensor tests scripts

smoke: venv
	$(BIN)/python scripts/smoke.py

run: venv
	$(BIN)/meshcore-ha-sensor --config $(CONFIG)

docker:
	docker build -t meshcore-ha-sensor .

research:
	bash scripts/fetch-research.sh

clean:
	rm -rf build dist *.egg-info .pytest_cache .ruff_cache
