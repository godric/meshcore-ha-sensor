# AGENT.md — openHop Virtual Sensor Node plugin

> Living design + working notes for this repository. **Keep this file updated**
> as decisions change. It is the single source of truth for architecture,
> protocol facts, and how to run/test locally.

## 1. Goal

Build a **publishable openHop Repeater plugin** that puts a **dedicated,
distinct MeshCore *sensor* node** on the mesh (its own name/identity, advertised
as node type *Sensor*), which answers MeshCore telemetry queries.

- **Phase 1 (done, verified on-air):** the sensor node exposes a few items, each
  producing **random values**, encoded as MeshCore telemetry (CayenneLPP) and
  returned in response to `GET_TELEMETRY_DATA`.
- **Phase 2 (current):** map those items to **Home Assistant entities** — design
  in §4.1; implemented, pending a run against a live HA instance.

**Explicit product constraint (from the user):** the sensor MUST appear as a
**separate, dedicated node** — NOT piggybacked on the Repeater's own identity or
a hosted Companion's telemetry.

## 2. Ground-truth sources

Cloned read-only under `.research/` (git-ignored):

| What | Path | Notes |
|------|------|-------|
| MeshCore firmware (protocol truth) | `.research/MeshCore` | C++; `examples/simple_sensor` is the reference sensor node |
| openHop Repeater | `.research/openhop_repeater` | Python daemon; hosts identities, plugin manager |
| openHop NOMAD plugin | `.research/openhop-nomad-plugin` | reference **external** plugin (Companion-client model) |
| `openhop_core` 1.1.3 (unpacked wheel) | `.research/ohc113` | version the Repeater pins (`pyproject.toml`); citations below use it |
| `openhop_core` 1.1.1 (unpacked wheel) | `.research/ohc` | NOMAD's pin; the key constants cited here match 1.1.3 in value (files otherwise differ) |

Re-clone: see `scripts/fetch-research.sh`.

## 3. Protocol facts (verified against firmware + openhop_core)

### 3.1 Advertising as a sensor
- Node type lives in the **low nibble of advert `app_data[0]`**:
  `ADV_TYPE_NONE=0, CHAT=1, REPEATER=2, ROOM=3, SENSOR=4`
  (`MeshCore/src/helpers/AdvertDataHelpers.h:7-16`;
  `ohc/openhop_core/companion/constants.py:12-16`).
- openhop_core flags byte constants (`ohc/openhop_core/protocol/constants.py:70-77`):
  `ADVERT_FLAG_IS_SENSOR=0x04`, `ADVERT_FLAG_HAS_NAME=0x80`,
  `ADVERT_FLAG_HAS_LOCATION=0x10`, `HAS_FEATURE1=0x20`, `HAS_FEATURE2=0x40`.
- Advert app_data layout (`AdvertDataHelpers.cpp:4-26`):
  `app_data[0]=type|flags`; then if LOCATION: `lat int32 LE (deg*1e6)` + `lon int32 LE`;
  if FEAT1: `u16 LE`; if FEAT2: `u16 LE`; if NAME: UTF-8 name (remainder).

### 3.2 Telemetry query/response (mesh app layer, inside the encrypted datagram)
- Packet types (low nibble of header byte, `MeshCore/src/Packet.h:19-32`):
  `REQ=0x00`, `RESPONSE=0x01`, `TXT_MSG=0x02`, `ACK=0x03`, `ADVERT=0x04`,
  `ANON_REQ=0x07`, `PATH=0x08`.
- **Request** plaintext (after decrypt): `[tag/timestamp u32 LE][req_type u8][payload]`.
  Request opcodes (`simple_sensor/SensorMesh.cpp:49-54`,
  `ohc/openhop_core/node/handlers/protocol_request.py:20-25`):
  `LOGIN=0x00, GET_STATUS=0x01, KEEP_ALIVE=0x02, GET_TELEMETRY_DATA=0x03,
  GET_AVG_MIN_MAX=0x04, GET_ACCESS_LIST=0x05, GET_NEIGHBOURS=0x06, GET_OWNER_INFO=0x07`.
  For `GET_TELEMETRY_DATA` the 4-byte payload is `[inverse_perm_mask u8][3 reserved]`
  (+ optional random padding). `perm_mask = ~payload[0]`
  (`SensorMesh.cpp:173-197`; `MyMesh.cpp:1607-1663`).
- **Response** plaintext: `[reflected tag u32 LE][CayenneLPP bytes]`
  (`SensorMesh.cpp:173-197`).
- Telemetry permission bits (`SensorManager.h:6-10`,
  `protocol/constants.py:119-121`): `TELEM_PERM_BASE=0x01` (battery),
  `TELEM_PERM_LOCATION=0x02`, `TELEM_PERM_ENVIRONMENT=0x04`.
- Telemetry channels: `TELEM_CHANNEL_SELF=1`. Firmware always emits
  `addVoltage(channel 1, battery)` first, `addGPS(channel 1, …)` with LOCATION,
  then per-sensor entries on channels `2..N` (`EnvironmentSensorManager.cpp:246-679`).
  **This plugin sends no battery entry** (a virtual node has none; base-only ⇒
  empty body) and sends GPS on ch1 (0x88, `cayenne_lpp.encode_gps`, altitude 0)
  only when `latitude`/`longitude` are set (null or 0/0 = unset).

### 3.3 CayenneLPP wire format
- Library: electroniccats/CayenneLPP **1.6.1**. Per item: `[channel u8][type u8][value bytes]`.
- Values are **big-endian (MSB first)**, scaled in **single-precision float**
  (value and multiplier) then **truncated toward zero** — e.g. `4.2 V ->
  _f32(_f32(4.2)*_f32(100)) = 419.99998 -> 419` (0x01A3), NOT 420. The
  authoritative encoder is `ohc113/openhop_core/protocol/cayenne_lpp.py`
  (mirrors electroniccats/CayenneLPP; types/mults in `LPPDataHelpers.h` under
  `MeshCore/src/helpers/sensors/`). Our `openhop_sensor_node/cayenne_lpp.py`
  reproduces it byte-for-byte for the six supported types — proven across a
  value sweep by `scripts/check_lpp_parity.py`. `current` is **signed**; we
  **reject** out-of-range values instead of the firmware's silent low-byte wrap.
- Payload budget: a telemetry RESPONSE (4-byte tag + LPP) must fit one MeshCore
  packet (`MAX_PACKET_PAYLOAD` minus header/MAC/padding, order of ~150–170 B).
  `build_items` rejects a configured set whose self GPS entry (11 B, when a
  location is set) + item entries exceed `MAX_TELEMETRY_LPP_BYTES` (128,
  deliberate headroom).

### 3.4 Companion frame protocol (the NOMAD/phone model — NOT our path, see §4)
- Frame: `prefix(1) | len(u16 LE) | payload`. `'<' 0x3C` = app→node,
  `'>' 0x3E` = node→app. Payload[0] = command/response/push code; push codes ≥ `0x80`.
  (`ohc/openhop_core/companion/constants.py:250-263`.)
- Full CMD/RESP/PUSH tables in that file. A phone/Companion client can `CMD_SEND_TELEMETRY_REQ`
  (=39) to **query others**; the node pushes back `PUSH_CODE_TELEMETRY_RESPONSE`
  (=0x8B). There is **no command to *serve* your own telemetry** as the attached
  client — the node answers on its own.

## 4. Architecture decision (the crux)

### What does NOT work
1. **Companion-client plugin (NOMAD model).** A Repeater-hosted Companion's
   `adv_type` is **forced to CHAT** — config `adv_type` is explicitly ignored
   (`openhop_repeater/repeater/companion/utils.py:18`
   `_COMPANION_IGNORED_BRIDGE_KEYS = {"max_channels","adv_type"}`). And its
   *high-level* telemetry commands only *query* others, never *serve* your own.
   → a hosted Companion cannot be a Sensor. (The *raw* bridge is a separate
   capability — see B-raw below.)
2. **Piggyback on the Repeater identity.** Only the `repeater` identity is
   registered for telemetry (`repeater/main.py:738`), answered from the internal
   `sensor_manager` (`handler_helpers/protocol_request.py:265-307`). That is the
   Repeater's *own* node, not a separate node. **Rejected by product constraint.**
3. **Internal `repeater/sensors/<type>.py` module** (`docs/adding_sensors.md`).
   Real + documented, but feeds the Repeater's own identity telemetry, not a
   dedicated node. Also not an installable wheel. **Rejected.**

### Hard RF constraint
- The MeshCore Wi-Fi/USB modem transport is **single-client**: a new TCP client
  **evicts** the previous one (`MeshCore .../SerialWifiInterface.cpp:56-65`). So a
  standalone plugin node and a Repeater **cannot share one modem** over TCP.

### Direction: Path B (user decision) — dedicated plugin-owned SENSOR node
Invariant: the plugin MUST own the sensor **value logic** (random now, HA later);
openHop must not contain sensor logic. Where the **identity/keys** live is the key
tradeoff between the two mechanisms (B-raw: plugin holds keys; B-rpc: Repeater
holds keys, plugin supplies semantic values):

- **B-raw — ride the existing raw Companion bridge (no openHop change). IMPLEMENTED
  (`openhop_sensor_node/mesh_transport.py`, `transport.mode=companion_raw`).**
  The Repeater pushes *all* OTA RX to connected companion clients as
  `PUSH_CODE_LOG_RX_DATA` (0x88) pre-dedup (`main.py:747`, `frame_server/push.py:362`),
  and `CMD_SEND_RAW_PACKET` (65) transmits a complete wire packet **verbatim** on
  the shared radio (`frame_server/commands_messaging.py:642` → `base_send.py:626` →
  `RepeaterCompanionBridge` `packet_injector`). The plugin holds its **own** sensor
  keypair, watches 0x88 for REQs to its hash, and injects encrypted RESPONSE/ADVERT
  packets — a distinct SENSOR node using the Repeater as a dumb radio bridge (also
  sidesteps the single-client modem limit). Reuses `openhop_core` as codec
  (`ProtocolRequestHandler` for REQ→RESPONSE, `PacketBuilder.create_advert`,
  `Identity`/`CryptoUtils`). **Hardened:** command lock + response demux + OK/ERR
  confirmation + connection-invalidate on timeout/desync; single serial RX worker
  (bounded) so replay watermark + ADVERT/REQ order can't race; advert signature
  verification; atomic 0600 identity persistence (refuses to rotate on a bad file);
  learned senders + replay watermarks persisted to `known_senders.json` (bounded
  1024, LRU by last verified advert; new sender / answered REQ written at once,
  `last_seen` refreshes batched ≤1/min; unreadable file ignored, not fatal).
  Verified by unit + fake-TCP-server tests (`tests/test_mesh_transport.py`).
  **Caveats:** 0x88 truncates raw to `MAX_PAYLOAD_SIZE-3 = 173` bytes (fine for the
  small sensor REQ/RESPONSE, not lossless for every MeshCore packet); grants broad
  raw-RF injection. **The on-air loop (real modem) is NOT yet exercised** — see §7.
- **B-rpc — narrow upstream telemetry-provider hook (PR).** openHop hosts the
  sensor identity (owns keys/routing/crypto/LPP encoding); on an inbound
  `GET_TELEMETRY_DATA` it calls the plugin with request metadata (sender,
  permissions, deadline) — or reads a pushed last-value cache — and the plugin
  returns **semantic** readings (item id/type/value), never raw packets. Safer,
  smaller plugin, keeps the wheel catalogue-installable; needs a Repeater PR and
  a **scoped feed credential / local socket** (NOT the admin-equivalent REST
  token).

Rejected earlier alternative **Path A** (plugin owns the modem via `TCPLoRaRadio`)
conflicts with the single-client modem constraint above — a co-running Repeater
can't share that modem.

**Status: B-raw works on-air.** The phase-1 telemetry core + the **B-raw** mesh
transport are implemented, unit/fake-server tested, AND **verified on real RF**
(EU/UK Narrow, via an openHop modem): the plugin runs as a dedicated SENSOR node
(its own key), floods a SENSOR advert that other nodes discover, learns a
requester from its signed advert, and answers a live `GET_TELEMETRY_DATA` from a
phone with the CayenneLPP values — while the Repeater keeps the single modem.
Observed on-air, low priority: ~a few seconds from REQ to injected RESPONSE
(command-lock/airtime), and clients that retry the *same* timestamp are correctly
dropped as replays (a lost first reply then yields nothing until a new request).

### 4.1 Phase 2: Home Assistant value source (`home_assistant.py`)
- **Pull via HA REST** (`GET /api/states/<entity_id>`, bearer long-lived token),
  stdlib `urllib` in a worker thread — no new runtime dependency, no broker.
  MQTT was the alternative; rejected for now (needs a broker, and telemetry is
  request-driven anyway).
- **Cache, never fetch on the RF path.** `ProtocolRequestHandler` calls
  `SensorNode.telemetry_lpp` **synchronously** (`mesh_transport._on_get_telemetry`),
  so a background `HomeAssistantPoller` (started/stopped by `SensorNode`) refreshes
  a per-item cache every `home_assistant.poll_interval_seconds`; providers read it.
- **Unavailable ⇒ omit the item** (other items keep their channels, like firmware
  omitting an absent sensor): not yet fetched, non-numeric state, unconvertible
  unit, out of LPP range, or older than `max_age_seconds`.
  Transport errors keep the last good value until it ages out; an explicit
  `unavailable` drops it immediately.
- Units are converted to each type's LPP unit (`UNIT_CONVERSIONS`, one table per
  type); `analog_input`/`generic_sensor` are unitless passthrough. Item `unit`
  overrides the entity's `unit_of_measurement` (required for attributes).
- `lpp_type` is optional for HA items: inferred per fetch from `device_class`
  (`DEVICE_CLASS_LPP_TYPES`); unmapped/missing class → unitless fallback
  (`fallback_lpp_type`: `analog_input`, else `generic_sensor` if out of ±327.67).
  Providers return `(lpp_type, value)`, and the
  payload budget counts inferred items at `MAX_ENTRY_SIZE`. Attribute items need
  an explicit `lpp_type`. Log on state change only, so a down HA doesn't flood
  the plugin log.
- **Channels:** item `channel` (2..255, default 2) bundles readings like firmware
  (one sensor → one channel, several types). Same-type readings on one channel
  are allowed (user's call; firmware never emits them) and sent in config order —
  unverified how the MeshCore app displays duplicates. Readings are emitted
  grouped by channel.
- Token lives in `config.json` (plugin settings API/UI is the only config channel
  the plugin manager offers; it passes no custom env). Admin Repeater tokens can
  read it — document: use a dedicated HA user.

## 5. Repo layout

```
openhop-plugin.json      # plugin manifest (schema 1)
config.default.json      # seeded to $OPENHOP_PLUGIN_DATA/config.json on install
pyproject.toml           # wheel build (setuptools); data-files ship manifest+defaults
openhop_sensor_node/
  config.py              # Settings: load from $OPENHOP_PLUGIN_DATA/config.json + env
  cayenne_lpp.py         # dependency-free CayenneLPP encoder + type table
  sensors.py             # sensor-item model + value providers (random | home_assistant)
  home_assistant.py      # HA REST client, unit conversion, background poller + cache
  telemetry.py           # GET_TELEMETRY_DATA request parse + response build
  node.py                # SensorNode orchestration (transport-neutral)
  transport.py           # MeshTransport interface + LoopbackTransport (demo/tests)
  mesh_transport.py      # CompanionRawTransport: B-raw dedicated SENSOR node
  main.py                # entrypoint `openhop-sensor-node`
tests/                   # pytest: cayenne, sensors, telemetry, node, config, main,
                         #   mesh_transport, home_assistant (fake HA HTTP server)
harness/                 # local test rig (docker repeater + plugin manager)
scripts/                 # fetch-research.sh, smoke.py, check_lpp_parity.py
```

## 6. Local test harness

See `harness/README.md`. Summary:
- `make -C harness up` runs `openhop/openhop-repeater:main` in Docker with the
  **plugin manager enabled** and `radio_type: null` (boots without RF) so we can
  validate install/enable/logs quickly. Web/API on `http://127.0.0.1:8000`.
- `make build` builds the wheel; `make install` uploads it via
  `POST /api/plugins/install`; `make enable` / `make logs` drive lifecycle.
- API token: `make token` reads it from the running container.
- The no-RF harness validates plugin **lifecycle + demo telemetry** only
  (`transport.mode=none`); it does not put the node on a mesh. Use §7 for that.

## 7. On-air B-raw spike (needs the real modem)

Proven locally (`tests/test_mesh_transport.py`): handshake, SENSOR advert
build/inject (OK), REQ→RESPONSE decrypt, replay reject, ERR/oversized handling.
**Verified on-air** (EU/UK Narrow via an openHop modem): SENSOR advert TX'd and
discovered by other nodes as type Sensor; a phone's `GET_TELEMETRY_DATA` was
answered with the CayenneLPP values (path-return over FLOOD). Procedure below
reproduces it.

Procedure with your `openhop_modem`:
1. Point the harness Repeater at the modem: in `harness/config.yaml` set
   `radio_type: modem_tcp` with `modem_tcp.host/port/token`, then **delete
   `harness/config-runtime/`** so `make up` re-seeds from the edited template
   (the runtime copy is otherwise kept). The plugin does NOT open the modem
   itself — it rides the Repeater's radio, so the single-client limit is not hit.
2. Add a Companion identity as the plugin's bridge, under `identities.companions`:
   `{ name: sensor-bridge, identity_key: <64-hex seed>, settings: { tcp_port: 5001,
   bind_address: 127.0.0.1 } }`. **Bind to loopback** — this frame server permits
   raw packet injection and must not be exposed on the LAN. It is only the plugin's
   radio bridge; we never advertise it. (Generate `identity_key` via the Repeater
   UI/API, or a 32-byte/64-hex seed.)
3. Configure the plugin: `transport.mode=companion_raw`,
   `companion_host=127.0.0.1`, `companion_port=5001` (plugin settings API or
   `$OPENHOP_PLUGIN_DATA/config.json`); enable it.
4. Expected plugin logs: "connected to Companion bridge", "sent SENSOR advert".
5. On the querying node (phone MeshCore app / second node): it must **advertise
   once** — a REQ carries only the sender's 1-byte hash, so the plugin resolves
   the sender only from a verified ADVERT it has heard. Expect a "learned sender
   0x.." log on the plugin. (If a REQ arrives from an unheard sender, the plugin
   ignores it — same as firmware contacts.) Learned senders survive plugin
   restarts ("restored N known sender(s)" at startup).
6. The node should appear as type **Sensor** with the configured `node_name`.
   Request telemetry: expect "answered telemetry REQ (N-byte response)" and the
   CayenneLPP items decode to the random values. Replaying the same request must
   NOT produce a second response.

## 8. Conventions
- Python ≥ 3.10, `ruff` (line-length 100), `pytest` (+ `pytest-asyncio`).
- Runtime dep: `openhop-core==1.1.3` (MeshCore codec: packets/crypto/identity/LPP),
  pinned to the Repeater's version so wire formats match. The phase-1 telemetry
  core (`cayenne_lpp`, `sensors`, `telemetry`) stays import-light and is checked
  byte-for-byte against the authoritative encoder via `scripts/check_lpp_parity.py`.
- Do not commit `.research/` (git-ignored).

## 9. Open questions / TODO
- [x] ~~Run the §7 on-air spike~~ — **done**: SENSOR advert + live telemetry query
      answered over real RF (EU/UK Narrow).
- [ ] Polish observed on-air: reduce REQ→RESPONSE latency (low priority; likely
      command lock + airtime, unmeasured).
- Same-timestamp retries are **intentionally dropped**: firmware does the same
  (`simple_sensor/SensorMesh.cpp:533`, `timestamp > from->last_timestamp`);
  answering them would weaken replay protection.
- [ ] Draft the **B-rpc** upstream PR (hosted sensor identity + scoped feed API),
      informed by the spike, so the wheel stays catalogue-installable.
- [x] Phase 2: HA entity mapping — REST pull + cache (§4.1), unit/fake-HA tested
      and smoke-run through the real entrypoint.
- [ ] Run phase 2 against a live Home Assistant (real entities, token, units).
