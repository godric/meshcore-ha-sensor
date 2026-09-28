# openHop Virtual Sensor Node

An [openHop Repeater](https://github.com/openhop-dev/openhop_repeater) plugin whose
**goal** is a **dedicated MeshCore sensor node** on the mesh — a distinct node (its
own name/identity, advertised as node type *Sensor*) that answers MeshCore
telemetry queries.

- **Phase 1 (done):** the node exposes configurable items, each producing
  **random values**, encoded as MeshCore telemetry (CayenneLPP).
- **Phase 2 (implemented, not yet run against a live HA):** items can be sourced
  from **Home Assistant** entities (REST API, see below).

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
  "home_assistant": {"url": "http://homeassistant.local:8123", "token": "<long-lived access token>"},
  "items": [
    {"name": "outside", "lpp_type": "temperature", "source": "home_assistant", "entity_id": "sensor.outside_temperature"},
    {"name": "lounge", "lpp_type": "temperature", "source": "home_assistant", "entity_id": "climate.lounge", "attribute": "current_temperature", "unit": "°C"},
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

**Requesters must be heard once.** A telemetry request carries only a 1-byte
sender hash, so the node answers only senders whose signed advert it has heard
(like firmware contacts). Learned senders and their replay watermarks are kept in
`$OPENHOP_PLUGIN_DATA/known_senders.json` (up to 1024; least-recently-heard
evicted), so restarts and settings saves don't make your phone re-advertise.

`lpp_type` accepts one of the six types openHop's telemetry encoder supports
(`openhop_sensor_node/cayenne_lpp.py`): `temperature`, `relative_humidity`,
`barometric_pressure`, `voltage`, `current`, `power`. Items are assigned
telemetry channels `2..N` in order; channel `1` is the node's own battery
voltage.

### Item sources

- **`"source": "random"`** (default) — uniform value in `[min, max]`.
- **`"source": "home_assistant"`** — the numeric state of `entity_id`, or of
  `attributes[attribute]` when `attribute` is set. Requires `home_assistant.url`
  and `home_assistant.token` (HA profile → Security → *Long-lived access tokens*;
  `HOME_ASSISTANT_URL` / `HOME_ASSISTANT_TOKEN` env vars override them). The token
  is stored in plain text in `config.json`, and the Repeater's settings API can
  read it, so use a dedicated HA user whenever you can.

A background poller fetches every mapped entity each
`home_assistant.poll_interval_seconds` (default 30) and caches it. Mesh queries
are answered from that cache and never wait on HA. Values are converted to the
CayenneLPP unit (°C, %, hPa, V, A, W) using the entity's `unit_of_measurement`,
or the item's `unit` if set (needed for attributes, which carry no unit).
Common HA units are supported (°F, K, Pa/kPa/inHg/mmHg/psi, mV, mA, kW, …).

An item is **left out of the telemetry response** (the other items keep their
channels) when any of these hold:
- it has not been fetched yet;
- HA reports a non-numeric state such as `unavailable`;
- its unit is unknown;
- the value is outside the LPP type's range;
- the last good value is older than `home_assistant.max_age_seconds` (default 600).

If HA is unreachable, the node keeps serving the last good value until it hits
that age limit.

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
