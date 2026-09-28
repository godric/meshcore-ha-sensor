# Local test harness

A one-command openHop Repeater + plugin manager for iterating on this plugin.
The tracked `harness/config.yaml` ships fixed test identities and a quiet mesh
(see below). It defaults to `radio_type: modem_tcp` for the on-air spike (fill in
your modem's host/port/token); for a no-RF lifecycle test on any dev machine,
comment out `modem_tcp` and set `radio_type: null`.

## Prerequisites
- Docker + Docker Compose v2 (`docker compose`).
- `curl` and `python3` (for the Makefile helpers).

## Bring it up

From the repo root:

```bash
make up            # docker compose up -d (image: openhop/openhop-repeater:main)
```

- Web UI + API: <http://127.0.0.1:8000> (bound to loopback).
- First boot can take ~20s; the entrypoint seeds config then starts the daemon
  and the plugin manager.
- Edit config in the tracked template `harness/config.yaml`. `make up` copies it
  into `harness/config-runtime/` (git-ignored) and mounts THAT, so the
  container's config merge + generated `jwt_secret` never touch the source tree.
  Delete `harness/config-runtime/` to re-seed. Persistent state lives in the
  `harness-data` Docker volume.

## Test-mesh identities & quiet mode

`harness/config.yaml` is pre-configured to be a well-behaved test node:
- **Fixed repeater identity** (pubkey `2890aa…`, hash `0x28`) via an inline
  `!!binary` private key — stable mesh address across restarts.
- **Fixed `sensor-bridge` companion** (pubkey `ba989b…`, hash `0xba`) — the
  plugin's radio bridge, frame server on `127.0.0.1:5001` (loopback only, since it
  permits raw injection). Set the plugin to `transport.mode=companion_raw`,
  `companion_port=5001`.
- **`mode: monitor`** — the repeater does **not** repeat/flood mesh traffic, but
  the sensor bridge can still transmit. Keeps the local mesh quiet.
- **Adverts off** (`send_advert_interval_hours: 0`) — the repeater does not
  advertise itself; the companion bridge is never advertised either. (The plugin's
  own SENSOR node still adverts so it is discoverable — tune with the plugin's
  `advert_interval_seconds`.)

All keys here are **test-only**; never reuse them on a real deployment. To pick new
ones, generate a MeshCore key with the image
(`docker run --rm --entrypoint python openhop/openhop-repeater:main -c "import base64;from repeater.keygen import generate_meshcore_keypair as g; _,p=g(); print(p[:32].hex()); print(base64.b64encode(p[:32]).decode())"`)
— use the hex for a companion `identity_key`, the base64 for the repeater `!!binary`.

## API token

The install/enable/logs endpoints need a bearer token. `harness/config.yaml`
pre-sets `admin_password: admin123`, and `/auth/login` validates directly against
that config value, so:

```bash
make token         # prints a JWT via POST /auth/login
```

`harness/config.yaml` sets `setup_completed: true`, so the web UI **skips the setup
wizard** even though it keeps the default `admin123` password. The wizard gate is
purely "default password AND no `setup_completed` marker" — it does not inspect
your radio/identity config. If you see the wizard anyway, your
`harness/config-runtime/` copy is stale: **`rm -rf harness/config-runtime` and
`make up`** to re-seed from the edited template.

## Install / run the plugin

```bash
make install       # build wheel + POST /api/plugins/install
make enable        # POST /api/plugins/enable  {"id":"openhop.sensor"}
make ps            # plugin status
make logs          # tail plugin logs — you should see telemetry payloads logged
```

Iterate: **bump the version** (`pyproject.toml`, `openhop-plugin.json`,
`openhop_sensor_node/__init__.py`) and `make install` again after code changes —
reinstalling the *same* version keeps the previously installed package in the
plugin venv, so new code is silently not deployed. `make install` also does not
restart a running plugin: follow it with `make disable && make enable`, and check
the plugin log shows a fresh "starting virtual sensor node" line.

## Testing the mesh path

The plugin rides this Repeater's radio via the `sensor-bridge` companion (B-raw,
`AGENT.md` §4), so only the Repeater connects to the modem. **Important:** the
openhop_modem Wi-Fi/USB TCP transport is **single-client** — a new connection
evicts the previous one — so never point a second process at the same modem.
Full on-air procedure: `AGENT.md` §7.

## Tear down

```bash
make down                                  # stop (keeps the data volume)
docker volume rm harness_harness-data      # wipe persistent state
```
