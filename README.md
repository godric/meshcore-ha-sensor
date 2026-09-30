# MeshCore HA Sensor

A standalone app that puts a **dedicated MeshCore sensor node** on the mesh — a
distinct node (its own name/identity, advertised as node type *Sensor*) that
answers MeshCore telemetry queries with values from **Home Assistant** entities
or random ranges. It uses a MeshCore **companion radio** (stock WiFi/TCP
firmware) as its radio. No sensor firmware to write.

> **Status:** the telemetry core and mesh transport are unit-tested, and the node
> has been verified on real RF (EU/UK Narrow): other nodes discover it as a
> Sensor and a phone's telemetry request is answered. That on-air run went
> through an openHop Repeater's companion bridge, which speaks the same frames as
> stock firmware. A run against a stock companion is still pending. The Home
> Assistant source is tested against a fake HA WebSocket server, not yet a live one.

## How it works

A companion's own advert type is always *Chat*, and its high-level telemetry
commands only *query* other nodes. They never *serve* your own. So this app runs
its own MeshCore node (own keypair, `ADV_TYPE_SENSOR` adverts, encrypted
replies) and uses the companion only as a raw radio over its TCP frame interface:

- every received packet arrives as a `PUSH_CODE_LOG_RX_DATA` (0x88) frame;
- the node's adverts and telemetry replies are sent with `CMD_SEND_RAW_PACKET` (65).

## Companion requirements

- **MeshCore `companion_radio` firmware with WiFi/TCP** (e.g. the
  `*_companion_radio_wifi` builds, which listen on TCP port `5000`). Those
  builds take your WiFi network as the `WIFI_SSID` / `WIFI_PWD` build flags.
- **A current firmware.** `CMD_SEND_RAW_PACKET` is recent. Older firmware
  answers "unsupported". The app logs `companion firmware does not support
  CMD_SEND_RAW_PACKET` and never advertises.
- **The companion is dedicated to this app.** The firmware's TCP interface
  takes only one client, and a new connection drops the previous one. If your
  phone app connects over WiFi, the two keep kicking each other off. The WiFi
  builds have no Bluetooth, so use a separate companion for your phone.
- The companion still advertises its own *Chat* identity next to the sensor.
  That is harmless.

## Install & run

```bash
uv sync                              # Python 3.14 + locked deps into .venv (installs uv's Python if needed)
cp config.example.yaml config.yaml   # then edit it
uv run meshcore-ha-sensor --config config.yaml
```

`--config` defaults to `config.yaml` in the current directory. A missing or
invalid config stops the app with exit code 2 and a `configuration error: …`
message rather than serving bad telemetry. Stop it with Ctrl-C / SIGTERM. To run it as a
service, point a systemd unit (or similar) at the same command.

## Configuration

Config is a YAML file. Omitted keys take their defaults; unknown keys (typos, or
keys from an older version such as `transport`) are rejected. See
[`config.example.yaml`](config.example.yaml) for a commented starting point.
Example:

```yaml
node_name: balcony-weather
latitude: 51.5074
longitude: -0.1278
companion:
  host: 192.168.1.50
home_assistant:
  url: http://homeassistant.local:8123
  token: <long-lived access token>
items:
  - {name: outside, source: home_assistant, entity_id: sensor.outside_temperature}
  - {name: wind speed, source: home_assistant, entity_id: sensor.ws90_wind_speed, channel: 3}
  - name: lounge
    source: home_assistant
    entity_id: climate.lounge
    attribute: current_temperature
    lpp_type: temperature
    unit: "°C"
    channel: 4
  - {name: random, lpp_type: relative_humidity, channel: 5, min: 35.0, max: 65.0}
```

### Top-level keys

| Key | Default | Meaning |
|---|---|---|
| `node_name` | `"ha-sensor"` | Name in the node's advert. |
| `data_dir` | config file's directory | Where the generated identity is stored. Relative paths are relative to the config file. |
| `identity_key` | `""` | Node private-key seed, 64 hex chars (or a 128-hex expanded key). Empty = generate once (see below). |
| `latitude`, `longitude` | `null` | Node location in degrees (see below). Set both or neither. |
| `telemetry_permissions` | `7` | Most this node reveals to any requester, as bits: `0x01` base, `0x02` location, `0x04` items. A request gets its own mask AND this. |
| `advert_interval_seconds` | `3600` | How often the SENSOR advert is flooded. |
| `path_hash_mode` | `0` | Bytes each repeater adds to the SENSOR advert's path as it floods: `0` = 1, `1` = 2, `2` = 3 (MeshCore's `path_hash_mode`; match your mesh). Telemetry replies always use the requester's size, like firmware. |
| `allowed_requesters` | `[]` | Public keys (64 hex chars, quoted) allowed to request telemetry. Empty = public (see below). |
| `companion` | see below | The companion radio the node talks through. `host` is required. |
| `home_assistant` | see below | HA connection; only needed if an item uses it. |
| `items` | required | The readings the node serves, at least one (see [Items](#items)). |
| `log_level` | `"INFO"` | `DEBUG`, `INFO`, `WARNING`, `ERROR`. |

Environment variables named after a key in upper case (`NODE_NAME`, `LATITUDE`,
`LONGITUDE`, `TELEMETRY_PERMISSIONS`, `ADVERT_INTERVAL_SECONDS`, `PATH_HASH_MODE`,
`LOG_LEVEL`) override the config file.

**`path_hash_mode`** behind an openHop companion: openHop re-applies its own
Repeater's `mesh.path_hash_mode` to every freshly originated flood it is handed,
so there the Repeater's setting wins, for adverts and replies alike. A stock
companion sends the packets exactly as built.

**`identity_key`** — the sensor node's own private-key seed. Leave empty to
auto-generate once and persist it at `<data_dir>/sensor_identity.hex` (mode
0600). Set it to a fixed seed to make the node's mesh address (its public key/hash)
**stable and portable** — it then takes precedence over the on-disk file and
survives data wipes as long as you keep the value.

**`latitude` / `longitude`** — `0, 0` also counts as unset. When set, the SENSOR
advert carries the location and telemetry channel `1` holds a GPS reading (like
firmware `addGPS`, altitude `0`) for requesters with the location bit. There is
no battery reading: a virtual node has no battery, so a base-only request gets
an empty response.

**Who gets answered** is set by `allowed_requesters`:

- **A list of public keys: only those nodes are answered.** Each is the full
  64-hex-character key, e.g. from the MeshCore app's contact details or a shared
  contact link, quoted in YAML. Their keys are known up front, so they don't need to
  have advertised or to be the companion's contacts; anyone else is ignored, even
  a node the companion knows. This is the sensor's whitelist (MeshCore firmware
  sensors answer only their access list).
- **Empty (default): public.** Anyone the companion knows is answered. A telemetry
  request carries only a 1-byte sender hash, so the node can only answer senders
  whose signed advert the companion has heard. On connect it loads the companion's
  stored contacts. After that, the companion reports every verified advert it
  hears, including ones it does not store (auto-add off for that node type, hop
  limit, or a full table). Senders learned that way are kept in memory only (up to
  1024, least recently heard dropped); after a restart they must advertise again
  unless the companion stored them. The app logs a warning if the companion reports
  its contact table full.

Either way, `telemetry_permissions` caps what any requester gets, and replay
watermarks are kept in memory, as MeshCore's own sensor firmware does.

### `companion`

A partial block is merged over these defaults.

| Key | Default | Meaning |
|---|---|---|
| `host` | required | The companion's IP address or hostname. |
| `port` | `5000` | The companion's TCP port (stock firmware: `5000`). |

### `home_assistant`

A partial block is merged over these defaults.

| Key | Default | Meaning |
|---|---|---|
| `url` | `""` | e.g. `http://homeassistant.local:8123`. Env `HOME_ASSISTANT_URL` overrides. |
| `token` | `""` | Long-lived access token (HA profile → Security). Env `HOME_ASSISTANT_TOKEN` overrides. |
| `max_age_seconds` | `600` | How long the last values are still served after the connection to HA drops. |
| `timeout_seconds` | `10` | Time allowed to connect, authenticate and subscribe. |

The token is stored in plain text in the config file: keep it readable only by
you (`chmod 600 config.yaml`), use a dedicated HA user whenever you can, or pass
it as `HOME_ASSISTANT_TOKEN` instead.

### Items

Each item is one telemetry reading.

| Key | Required | Meaning |
|---|---|---|
| `name` | no | Label for logs and error messages only; never sent (LPP has no names). Defaults to `entity_id`, then `lpp_type`. |
| `source` | no | `"random"` (default) or `"home_assistant"`. |
| `lpp_type` | random: yes; HA: no | What the reading is — see [LPP types](#lpp-types). HA items without it infer it from `device_class`. |
| `channel` | no | LPP channel `2`–`255`, default `2` (see [Channels](#channels)). |
| `min`, `max` | no | `random` only: uniform range, default `0`–`1`. Both ends must fit the type. |
| `entity_id` | HA: yes | e.g. `sensor.outside_temperature`. |
| `attribute` | no | HA only: read `attributes[attribute]` instead of the state. Needs an explicit `lpp_type`. |
| `unit` | no | HA only: the unit the value is in, overriding the entity's `unit_of_measurement` (needed for attributes, which carry none). Must be one the type accepts. |

### LPP types

The CayenneLPP types MeshCore firmware encodes (`meshcore_ha_sensor/cayenne_lpp.py`,
matching `LPPDataHelpers.h`). The type decides the unit the app displays; HA
values are converted into it from any accepted unit.

| `lpp_type` | ID | Wire unit / resolution | Range | HA units accepted (converted) |
|---|---|---|---|---|
| `temperature` | 0x67 | 0.1 °C | ±3276.7 | °C, °F, K |
| `relative_humidity` | 0x68 | 0.5 % | 0–127.5 | % |
| `barometric_pressure` | 0x73 | 0.1 hPa | 0–6553.5 | hPa, mbar, Pa, kPa, bar, cbar, mmHg, inHg, psi |
| `voltage` | 0x74 | 0.01 V | 0–655.35 | V, mV, kV |
| `current` | 0x75 | 0.001 A | ±32.767 | A, mA |
| `power` | 0x80 | 1 W | 0–65535 | W, mW, kW, MW |
| `luminosity` | 0x65 | 1 lx | 0–65535 | lx |
| `percentage` | 0x78 | 1 % | 0–255 | % |
| `concentration` | 0x7D | 1 ppm | 0–65535 | ppm, ppb |
| `direction` | 0x84 | 1 ° | 0–65535 | ° |
| `distance` | 0x82 | 0.001 m | 0–4,294,967.295 | m, mm, cm, km, in, ft, yd, mi |
| `energy` | 0x83 | 0.001 kWh | 0–4,294,967.295 | kWh, Wh, MWh, MJ, GJ |
| `frequency` | 0x76 | 1 Hz | 0–4,294,967,295 | Hz, kHz, MHz, GHz |
| `altitude` | 0x79 | 1 m | ±32767 | m, km, ft |
| `analog_input` | 0x02 | 0.01, no unit | ±327.67 | any (sent as-is) |
| `generic_sensor` | 0x64 | whole numbers, no unit | 0–4,294,967,295 | any (sent as-is) |

- Values are truncated to the resolution, not rounded (21.37 °C → 21.3).
- A value outside the range isn't sent; that reading is left out of the response.
- `gps` (0x88) is not an item type: it is the node's own location on channel 1.

### Channels

Channel `1` is the node's own GPS location. Like MeshCore firmware — which puts a
BME280's temperature, humidity, pressure and altitude all on one channel — a
channel bundles any number of readings, so a receiver shows them as one sensor.
Readings of the **same type** may also share a channel (firmware never does
this): LPP carries no names, so the receiver sees e.g. two `analog_input` values
on ch2 distinguished only by their order, which follows the config. Whether your
app shows both depends on the app; if it merges them, give one another `channel`.

The response lists readings grouped by channel, in config order within a
channel. Bundling saves no bytes: every reading carries its own 2-byte header.
The whole response must fit 88 LPP bytes, so a reply fits one packet even for
a requester many hops away; a config that could exceed it is rejected at startup.

### Home Assistant items

`lpp_type` may be omitted: it is then taken from the entity's `device_class`
(`illuminance` → `luminosity`, `wind_direction` → `direction`,
`precipitation`/`distance` → `distance`, `humidity` → `relative_humidity`,
`battery`/`moisture` → `percentage`, …; see `DEVICE_CLASS_LPP_TYPES`). An entity
whose class has no LPP type (e.g. `wind_speed`, or no class at all like most
UV-index sensors) is sent unitless, its number unconverted: `analog_input`, or
`generic_sensor` when the value doesn't fit ±327.67. Set `lpp_type` explicitly to
keep the type fixed.

The node keeps a WebSocket connection to HA (`/api/websocket`) and subscribes to
the mapped entities. HA sends their current state, then pushes every change, and
the node caches it. Mesh queries are answered from that cache and never wait on
HA.

An item is **left out of the telemetry response** (the other readings are
unaffected) when any of these hold:
- the entity has not been received yet, does not exist, or was removed;
- HA reports a non-numeric state such as `unavailable`;
- its unit is not convertible;
- the value is outside the LPP type's range;
- the connection to HA has been down for longer than `home_assistant.max_age_seconds`.

If HA becomes unreachable, the node keeps serving the last values until that
limit and reconnects on its own (backoff 1 s up to 60 s). After reconnecting it
starts again from HA's current states.

## Docker

```bash
mkdir config && cp config.example.yaml config/config.yaml   # then edit it
docker compose up -d --build
docker compose logs -f
```

The image (`Dockerfile`, Python 3.14 slim) runs `meshcore-ha-sensor --config
/config/config.yaml` as uid/gid 1000. `compose.yaml` mounts `./config` at
`/config`. That folder holds your `config.yaml` and the generated
`sensor_identity.hex`, so keep it to keep the node's mesh address. It must be
writable by uid 1000; if it isn't, the app stops with a `configuration error`
saying so. Either `chown 1000:1000 config` or set `user:` in `compose.yaml`.

- The companion and Home Assistant are reached over the network. Use their LAN
  addresses in the config; `localhost` means the container itself.
- To keep the Home Assistant token out of `config.yaml`, put
  `HOME_ASSISTANT_TOKEN=…` in a `.env` file next to `compose.yaml`.
- `docker compose stop` sends SIGTERM; the node disconnects cleanly and exits 0.

Without compose: `docker build -t meshcore-ha-sensor .` then
`docker run -d --restart unless-stopped -v "$PWD/config:/config" meshcore-ha-sensor`.

## Develop & test

The project is managed with [uv](https://docs.astral.sh/uv/): `pyproject.toml`
declares the dependencies, `uv.lock` pins them, `.python-version` pins Python.

```bash
uv sync                                # .venv with the app, its deps and the dev tools
uv run pytest                          # unit tests
uv run ruff check .                    # lint
uv run scripts/smoke.py [config.yaml]  # print the telemetry a config would serve (no radio)
uv run meshcore-ha-sensor              # run with ./config.yaml (--config PATH to override)
uv lock --upgrade                      # refresh the pinned dependency versions
bash scripts/fetch-research.sh         # (re)fetch protocol ground truth into .research/
```

## License

MIT — see [`LICENSE`](LICENSE).
