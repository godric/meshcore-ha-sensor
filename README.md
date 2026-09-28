# openHop Virtual Sensor Node

An [openHop Repeater](https://github.com/openhop-dev/openhop_repeater) plugin whose
**goal** is a **dedicated MeshCore sensor node** on the mesh — a distinct node (its
own name/identity, advertised as node type *Sensor*) that answers MeshCore
telemetry queries.

- **Phase 1 (current):** the node exposes configurable items, each producing
  **random values**, encoded as MeshCore telemetry (CayenneLPP).
- **Phase 2 (planned):** map those items to **Home Assistant** entities.

> **Status: phase 1 works on-air.** Two layers are implemented and tested: (1) the
> telemetry core (CayenneLPP encoding byte-verified against `openhop_core`, the
> `GET_TELEMETRY_DATA` codec, sensor items); and (2) the **B-raw** mesh transport
> (`transport.mode=companion_raw`) — a dedicated SENSOR node that rides the
> Repeater's raw Companion bridge, with its own keypair, `ADV_TYPE_SENSOR`
> self-adverts, and encrypted telemetry replies. Verified on real RF (EU/UK
> Narrow): other nodes discover it as a Sensor and a phone's telemetry request is
> answered. Reproduce with [`AGENT.md`](AGENT.md) §7. `transport.mode=none` is a
> demo mode that just samples and logs telemetry locally.

## Why a dedicated node (not a Companion)

A Repeater-hosted Companion's advert type is forced to *Chat*, and the Companion
frame protocol's high-level telemetry commands only *query* others, never *serve*
your own — so a Companion cannot be a sensor. This plugin therefore runs its own
MeshCore node, using the Repeater's Companion frame server as a raw radio bridge
(0x88 raw RX + `CMD_SEND_RAW_PACKET`). Full rationale and the alternative upstream
"B-rpc" hook are in `AGENT.md` §4.

## Configuration

Config lives in `$OPENHOP_PLUGIN_DATA/config.json` (seeded from
`config.default.json` on install). Example:

```json
{
  "node_name": "openhop-sensor",
  "identity_key": "",
  "battery_voltage": 4.1,
  "telemetry_permissions": 7,
  "poll_interval_seconds": 10.0,
  "advert_interval_seconds": 3600.0,
  "transport": {"mode": "companion_raw", "companion_host": "127.0.0.1", "companion_port": 5001},
  "items": [
    {"name": "temperature", "lpp_type": "temperature", "min": 18.0, "max": 26.0},
    {"name": "humidity", "lpp_type": "relative_humidity", "min": 35.0, "max": 65.0}
  ]
}
```

**`identity_key`** — the sensor node's own private-key seed (hex, 64 chars). Leave
empty to auto-generate once and persist it at `$OPENHOP_PLUGIN_DATA/sensor_identity.hex`.
Set it to a fixed seed to make the node's mesh address (its public key/hash)
**stable and portable** — it then takes precedence over the on-disk file and
survives data wipes as long as you keep the value. `advert_interval_seconds`
controls how often the node floods its SENSOR advert (default hourly).

`lpp_type` accepts one of the six types openHop's telemetry encoder supports
(`openhop_sensor_node/cayenne_lpp.py`): `temperature`, `relative_humidity`,
`barometric_pressure`, `voltage`, `current`, `power`. Items are assigned
telemetry channels `2..N` in order; channel `1` is the node's own battery
voltage.

## Develop & test

```bash
make venv        # .venv + editable install with dev deps
make test        # unit tests
make smoke       # decode the telemetry the node would emit (no hardware)
make build       # build the wheel
```

## Local Repeater harness

A one-command Dockerized Repeater (no radio hardware) to exercise
install/enable/logs. See [`harness/README.md`](harness/README.md):

```bash
make up          # start Repeater + plugin manager on http://127.0.0.1:8000
make install     # build + upload the wheel
make enable
make logs
```

## License

MIT — see [`LICENSE`](LICENSE).
