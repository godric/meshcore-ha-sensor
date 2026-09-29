# openHop Virtual Sensor Node — dev tasks.
#
#   make venv          create .venv and install dev deps (editable)
#   make test          run the unit tests
#   make lint          ruff check
#   make smoke         decode the telemetry config.example.yaml would serve (no radio)
#   make run           run the node with ./config.yaml (CONFIG=path to override)
#   make build         build the wheel into dist/
#   make research      (re)clone protocol ground-truth into .research/

PY ?= python3
VENV ?= .venv
BIN := $(VENV)/bin
CONFIG ?= config.yaml

.PHONY: venv test lint smoke run build research clean

venv:
	$(PY) -m venv $(VENV)
	$(BIN)/pip install -U pip
	$(BIN)/pip install -e ".[dev]"

test: venv
	$(BIN)/pytest

lint: venv
	$(BIN)/ruff check openhop_sensor_node tests scripts

smoke: venv
	$(BIN)/python scripts/smoke.py

run: venv
	$(BIN)/openhop-sensor-node --config $(CONFIG)

build: venv
	$(BIN)/pip install -U build
	$(BIN)/python -m build --wheel
	@ls -1 dist/*.whl

research:
	bash scripts/fetch-research.sh

clean:
	rm -rf build dist *.egg-info .pytest_cache .ruff_cache
