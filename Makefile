# openHop Virtual Sensor Node plugin — dev + local test harness.
#
#   make venv          create .venv and install dev deps (editable)
#   make test          run the unit tests
#   make lint          ruff check
#   make smoke         run the loopback telemetry smoke (no repeater needed)
#   make build         build the wheel into dist/
#   make up / down     start / stop the local Repeater harness (Docker)
#   make token         print an API bearer token from the running Repeater
#   make install       upload dist/*.whl to the running Repeater
#   make enable        enable the plugin
#   make logs          tail plugin logs
#   make ps            plugin status
#   make research      (re)clone protocol ground-truth into .research/

PY ?= python3
VENV ?= .venv
BIN := $(VENV)/bin
PLUGIN_ID := openhop.sensor
API ?= http://127.0.0.1:8000
ADMIN_USER ?= admin
ADMIN_PASS ?= admin123

.PHONY: venv test lint smoke build up down token install enable disable logs ps research clean

venv:
	$(PY) -m venv $(VENV)
	$(BIN)/pip install -U pip
	$(BIN)/pip install -e ".[dev]"

test: venv
	$(BIN)/pytest

lint: venv
	$(BIN)/ruff check openhop_sensor_node tests

smoke: venv
	$(BIN)/python scripts/smoke.py

build: venv
	$(BIN)/pip install -U build
	$(BIN)/python -m build --wheel
	@ls -1 dist/*.whl

up:
	@mkdir -p harness/config-runtime
	@[ -f harness/config-runtime/config.yaml ] || cp harness/config.yaml harness/config-runtime/config.yaml
	docker compose -f harness/docker-compose.yml up -d
	@echo "Repeater UI/API: $(API)  (first run may take ~20s to boot)"

down:
	docker compose -f harness/docker-compose.yml down

# Obtain a JWT via POST /auth/login (JSON body: username, password, client_id).
# Validates directly against security.admin_password in harness/config.yaml.
token:
	@curl -fsS -X POST "$(API)/auth/login" -H "Content-Type: application/json" \
		-d '{"username":"$(ADMIN_USER)","password":"$(ADMIN_PASS)","client_id":"harness"}' \
		| $(PY) -c 'import sys,json; d=json.load(sys.stdin); sys.exit("login failed: "+d.get("error","")) if not d.get("token") else print(d["token"])'

install: build
	@TOKEN=$$($(MAKE) -s token); \
	WHEEL=$$(ls -1 dist/*.whl | tail -1); \
	echo "Installing $$WHEEL"; \
	curl -fsS -X POST -H "Authorization: Bearer $$TOKEN" \
		-F "wheel=@$$WHEEL" "$(API)/api/plugins/install" | $(PY) -m json.tool

enable:
	@TOKEN=$$($(MAKE) -s token); \
	curl -fsS -X POST -H "Authorization: Bearer $$TOKEN" -H "Content-Type: application/json" \
		-d '{"id":"$(PLUGIN_ID)"}' "$(API)/api/plugins/enable" | $(PY) -m json.tool

disable:
	@TOKEN=$$($(MAKE) -s token); \
	curl -fsS -X POST -H "Authorization: Bearer $$TOKEN" -H "Content-Type: application/json" \
		-d '{"id":"$(PLUGIN_ID)"}' "$(API)/api/plugins/disable" | $(PY) -m json.tool

logs:
	@TOKEN=$$($(MAKE) -s token); \
	curl -fsS -H "Authorization: Bearer $$TOKEN" \
		"$(API)/api/plugins/logs?id=$(PLUGIN_ID)&tail=200" | $(PY) -m json.tool

ps:
	@TOKEN=$$($(MAKE) -s token); \
	curl -fsS -H "Authorization: Bearer $$TOKEN" "$(API)/api/plugins/$(PLUGIN_ID)" | $(PY) -m json.tool

research:
	bash scripts/fetch-research.sh

clean:
	rm -rf build dist *.egg-info .pytest_cache .ruff_cache
