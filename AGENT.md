# AGENT.md — MeshCore HA Sensor

> Living design + working notes for this repository. **Keep this file updated**
> as decisions change. It is the single source of truth for architecture,
> protocol facts, and how to run/test locally.

## 1. Goal

A **standalone app** that puts a **dedicated, distinct MeshCore *sensor* node**
on the mesh (its own name/identity, advertised as node type *Sensor*), which
answers MeshCore telemetry queries. It reaches the mesh through a **MeshCore
companion radio** (stock `companion_radio` WiFi/TCP firmware) used as a raw radio.
Configuration is a YAML file.

- **Phase 1 (done, verified on-air):** the sensor node exposes a few items, each
  producing **random values**, encoded as MeshCore telemetry (CayenneLPP) and
  returned in response to `GET_TELEMETRY_DATA`.
- **Phase 2 (current):** map those items to **Home Assistant entities** — design
  in §4.1; implemented, pending a run against a live HA instance.

**Explicit product constraint (from the user):** the sensor MUST appear as a
**separate, dedicated node** — not piggybacked on another node's identity or a
companion's own telemetry.

History: this started as an openHop Repeater plugin riding the Repeater's
companion frame server. On 2026-09-29 the user cut it over to a standalone app
(YAML config, stock companion), because stock companion firmware exposes the same
raw frames (§3.4). Plugin packaging, the Docker Repeater harness, and
`$OPENHOP_PLUGIN_DATA` are gone; `openhop_core` stays as the codec library (a
plain pip dependency; no openHop Repeater involved). Then renamed from
`openhop_sensor_node` to `meshcore_ha_sensor` (CLI `meshcore-ha-sensor`) and made
a private app: `pyproject.toml` is only for installing deps + the CLI, with
`Private :: Do Not Upload`; no wheel/publish target.

## 2. Ground-truth sources

Cloned read-only under `.research/` (git-ignored):

| What | Path | Notes |
|------|------|-------|
| MeshCore firmware (protocol truth) | `.research/MeshCore` | C++; `examples/companion_radio` is the radio we drive, `examples/simple_sensor` the reference sensor node |
| `openhop_core` 1.1.3 (unpacked wheel) | `.research/ohc113` | the pinned codec (`pyproject.toml`); citations below use it |
| `openhop_core` 1.1.1 (unpacked wheel) | `.research/ohc` | older copy, not re-fetched; §3 cites a few constants from it that match 1.1.3 in value |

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
  **This node sends no battery entry** (a virtual node has none; base-only ⇒
  empty body) and sends GPS on ch1 (0x88, `cayenne_lpp.encode_gps`, altitude 0)
  only when `latitude`/`longitude` are set (null or 0/0 = unset).

### 3.3 CayenneLPP wire format
- Library: electroniccats/CayenneLPP **1.6.1**. Per item: `[channel u8][type u8][value bytes]`.
- Values are **big-endian (MSB first)**, scaled in **single-precision float**
  (value and multiplier) then **truncated toward zero** — e.g. `4.2 V ->
  _f32(_f32(4.2)*_f32(100)) = 419.99998 -> 419` (0x01A3), NOT 420. The
  authoritative encoder is `ohc113/openhop_core/protocol/cayenne_lpp.py`
  (mirrors electroniccats/CayenneLPP; types/mults in `LPPDataHelpers.h` under
  `MeshCore/src/helpers/sensors/`). Our `meshcore_ha_sensor/cayenne_lpp.py`
  reproduces it byte-for-byte for the six supported types — proven across a
  value sweep by `scripts/check_lpp_parity.py`. `current` is **signed**; we
  **reject** out-of-range values instead of the firmware's silent low-byte wrap.
- Payload budget: `build_items` rejects a configured set whose self GPS entry
  (11 B, when a location is set) + item entries exceed `MAX_TELEMETRY_LPP_BYTES`
  (**88**). Why 88: a flood REQ is answered with a PATH-return that embeds the
  REQ's path (up to `MAX_PATH_SIZE` 64 B), AES-padded to 16 B blocks, and
  `CMD_SEND_RAW_PACKET` adds 2 B against the companion's `MAX_FRAME_SIZE` 176.
  Measured through `openhop_core` (test
  `test_reply_to_the_longest_path_fits_one_command_frame`): at ≤ 88 LPP bytes
  every path length (63 × 1-byte, 32 × 2-byte hashes) yields a 168 B frame; at
  92+ long paths give a 184 B frame (dropped) or no reply at all (128 B, the old
  budget, failed from a 30-byte path).

### 3.4 Companion frame protocol (our transport)
- Frame: `prefix(1) | len(u16 LE) | payload`. `'<' 0x3C` = app→node,
  `'>' 0x3E` = node→app. Payload[0] = command/response/push code; push codes ≥ `0x80`.
  (`ohc113/openhop_core/companion/constants.py`; firmware
  `src/helpers/esp32/SerialWifiInterface.cpp:91,144`.) Max payload
  `MAX_FRAME_SIZE = 176` (`src/helpers/BaseSerialInterface.h:5`).
- What we use, all present in stock `examples/companion_radio/MyMesh.cpp`:
  - `CMD_APP_START` (1), ≥ 8 bytes → `RESP_CODE_SELF_INFO` (`:1043`). Handshake.
  - `PUSH_CODE_LOG_RX_DATA` (0x88) `[code][snr*4][rssi][raw packet]`, pushed for
    **every** received packet, before dedup, while a client is connected
    (`MyMesh::logRxRaw :286`, called from `src/Dispatcher.cpp:199`). Packets with
    `raw + 3 > MAX_FRAME_SIZE` are **dropped**, not truncated. Fine for the small
    sensor ADVERT/REQ.
  - `CMD_SEND_RAW_PACKET` (65) `[65][priority][wire packet]` → `tryParsePacket` →
    `sendPacket`; `RESP_CODE_OK`, or `RESP_CODE_ERR` + `ERR_CODE_ILLEGAL_ARG` /
    `TABLE_FULL` (`:1996`). Firmware without it answers `ERR_CODE_UNSUPPORTED_CMD`
    (1). `openhop_core` dates it to companion protocol ver 12 (v1.15/1.16 dev
    family, `constants.py:166`); present in v1.17.1.
  - `CMD_GET_CONTACTS` (4) → `RESP_CODE_CONTACTS_START` (2, u32 count),
    `RESP_CODE_CONTACT` (3) per contact, `RESP_CODE_END_OF_CONTACTS` (4)
    (`:1191`, iterator `:2210`). Contact frame (`writeContactRespFrame :166`):
    `[code][pubkey 32][type][flags][out_path_len][out_path 64][name 32]`
    `[last_advert u32][lat i32][lon i32][lastmod u32]`.
  - Advert pushes (`onDiscoveredContact :353`): `PUSH_CODE_NEW_ADVERT` (0x8A, full
    contact frame) for a first-heard advertiser, `PUSH_CODE_ADVERT` (0x80,
    pubkey only) for a known one. `BaseChatMesh::onAdvertRecv` (`:156-177`) pushes
    NEW_ADVERT **even when it does not store the contact** (type not auto-added,
    beyond `autoadd_max_hops`, or table full, plus `PUSH_CODE_CONTACTS_FULL`
    0x90). Adverts reach `onAdvertRecv` only after `Mesh.cpp:280` verified the
    signature, and only with a name (`:122`).
  - Companion defaults (`NodePrefs.h`): `manual_add_contacts = 0` (auto-add
    all), `autoadd_config = 0` (no overwrite-oldest), `MAX_CONTACTS` 100
    (`MyMesh.h:59`; Heltec v3 WiFi build 350).
- A companion's *high-level* telemetry commands (`CMD_SEND_TELEMETRY_REQ` = 39 →
  `PUSH_CODE_TELEMETRY_RESPONSE` = 0x8B) only **query others**; there is no
  command to *serve* your own telemetry, and SELF_INFO hard-codes
  `ADV_TYPE_CHAT` (`:1053`). Hence §4.
- **Path hash size** (bits 6-7 of `path_len`; 1/2/3 bytes each repeater appends,
  `Mesh.cpp:338-350`). The originator picks it: own floods use
  `_prefs.path_hash_mode + 1` (`SensorMesh.cpp:827,905`), replies mirror the
  request (`sendFlood(..., packet->getPathHashSize())`, `SensorMesh.cpp:475-478`).
  We set our SENSOR advert's size from config `path_hash_mode` (default 0);
  `openhop_core` mirrors the request's size on replies (`protocol_request.py:335-392`).
  Stock `CMD_SEND_RAW_PACKET` sends verbatim. An **openHop** companion re-parses
  the bytes (losing `_path_hash_mode_applied`, `packet.py:282-286`) and its
  dispatcher re-applies the Repeater's `mesh.path_hash_mode` to every 0-hop flood
  (`dispatcher.py:742-753`), so behind openHop the Repeater's setting wins for
  adverts *and* replies.
- **openHop idle heartbeat:** its frame server sends `RESP_CODE_CURR_TIME` every
  15 s while idle (`frame_server/transport.py:164-187`); the reader drops it.

## 4. Architecture

### Why a dedicated node over a raw companion
- A companion identifies as *Chat* and cannot serve telemetry (§3.4), so the
  companion itself cannot be the sensor.
- Instead the app **holds its own sensor keypair** and uses the companion as a
  raw radio: it watches 0x88 for REQs to its 1-byte hash, and injects its own
  SENSOR ADVERTs and encrypted RESPONSEs with CMD 65. The companion firmware
  ignores packets for our hash (not its identity).
- **Requesters come from the companion** (user decision 2026-09-29, option "A";
  replaced our own advert parsing/verification + `known_senders.json`). On
  connect: `CMD_GET_CONTACTS` before the RX worker starts (REQs wait in the RX
  queue). Afterwards: NEW_ADVERT/ADVERT pushes (firmware-verified) add/refresh a
  pubkey. One in-memory table, LRU by last heard, bounded 1024. Raw 0x88 adverts
  are **ignored** (unverified). The companion's settings are never changed; a
  full table is logged once (`PUSH_CODE_CONTACTS_FULL`). Consequence: peers the
  companion did not store must re-advertise after an app restart.
- **Access control: `allowed_requesters`** (user request 2026-09-30). Non-empty =
  whitelist: those full 32-byte public keys are seeded as clients at startup
  (never evicted), companion contacts/pushes are ignored and `CMD_GET_CONTACTS`
  is skipped. So listed nodes are answered without ever advertising; others are
  refused even if heard. Empty = public (the companion-contacts behaviour above).
  Firmware parity: `simple_sensor` answers `GET_TELEMETRY_DATA` only for ACL
  members (`onPeerDataRecv` resolves the sender via `searchPeersByHash` over the
  ACL, `SensorMesh.cpp:483-534`); ACL entries come from admin-password login or
  CLI. We have no login/roles: a listed key gets telemetry up to
  `telemetry_permissions`; no per-key permission masks.
- **Guest login (`ANON_REQ`)** (2026-12-07): the MeshCore app logs in to a sensor
  before asking for telemetry; unanswered, it retries and never sends the REQ.
  `openhop_core`'s `LoginServerHandler` answers it (flood → PATH return, like
  `SensorMesh::onAnonDataRecv`). Granted under the access policy above (public:
  anyone; whitelist: listed keys), password ignored (no admin role), role
  GUEST. The login carries the full pubkey, so the sender is remembered and its
  follow-up REQ resolves without an advert.
- **Slow inject acks** (2026-12-07): an openHop bridge acks CMD 65 only once the
  packet went out on air, behind the repeater's traffic and duty-cycle budget
  (`packet_router.inject_packet`, serialized): seen 1.5 s to > 30 s. After
  `INJECT_TIMEOUT` (30 s) we stop waiting but keep the connection; the companion
  answers in order, so the overdue OK/ERR is skipped (`_late_acks`). After
  `MAX_LATE_ACKS` + 1 unconfirmed injects the link is dropped and re-established.
- **Advert schedule survives reconnects** (`_next_advert_at`): a flapping link no
  longer re-advertises on every connect; a failed advert retries after 5 min.
- **Reply routes** (2026-12-07, firmware `onPeerPathRecv`): a PATH packet from a
  known requester (sent after our PATH-return) is decrypted and its path stored
  as the client's `out_path`, so `openhop_core` answers its next direct REQ
  (and direct logins) directly instead of flooding. A flood login clears it.
  Memory only, like the replay watermarks.
- **Reply log (INFO)**: every reply logs what it answers, the requester's name
  (from the companion's contacts / NEW_ADVERT pushes) and full key, the inbound
  route (flood/direct + hop hashes) and the reply route; learned routes too.
  Hops are split at the width in the packet's own `path_len` bits 6-7 (chosen by
  its originator: a request carries the requester's width, a reply mirrors it;
  our `path_hash_mode` only sets our adverts' width). Each route is logged as a
  header with the whole chain (`2004 -> 27A1 -> 93B2 -> 64F6`, requester and
  this sensor at the ends), then one node per line with the repeater whose key
  starts with the hash (companion contacts of type repeater), left blank when
  several match. A flood reply has no fixed route; a direct request's route is
  consumed on the way, so neither shows hops.
- **Replay watermarks are memory-only**, matching firmware: `ClientACL::save`
  persists pubkey/permissions/sync_since/path/secret but not `last_timestamp`
  (`src/helpers/ClientACL.cpp:66-72`). A replayed REQ can be answered once after
  a restart.
- Codec reused from `openhop_core`: `ProtocolRequestHandler` for REQ→RESPONSE,
  `PacketBuilder.create_advert`, `Identity`/`CryptoUtils`.
- **Hardened:** command lock + response demux + OK/ERR confirmation +
  connection-invalidate on timeout/desync; single RX worker (bounded) so replay
  watermarks can't race; own pubkey never treated as a sender; atomic 0600
  identity persistence (refuses to rotate on a bad file). Verified by unit +
  fake-TCP-server tests (`tests/test_mesh_transport.py`).

### Companion constraints
- **Single TCP client.** `SerialWifiInterface` evicts the previous client when a
  new one connects (`SerialWifiInterface.cpp:57-65`). The app reconnects with
  backoff, so a phone on the same WiFi companion ping-pongs with it. Stock WiFi
  builds (e.g. `Heltec_v3_companion_radio_wifi`) define no `BLE_PIN_CODE` →
  no BLE. ⇒ the companion is **dedicated** to this app.
- **Custom multi-interface builds are unsafe to share.** `MultiSerialInterface`
  (`src/helpers/MultiSerialInterface.h:160`) writes every frame to every
  interface, so another client's `RESP_CODE_OK/ERR` could be taken as the reply
  to our CMD 65 (and vice versa). Not supported.
- The companion keeps advertising its own *Chat* identity. Harmless.
- Grants broad raw-RF injection to whoever reaches the TCP port; the firmware
  has no auth. Keep the companion on a trusted network.

**Status:** the transport is verified on real RF (EU/UK Narrow) through an
openHop Repeater's companion frame server, which implements the same frames as
stock firmware. The node was discovered as a Sensor, learned a requester from its
advert, and answered a live `GET_TELEMETRY_DATA` from a phone. Against a
**stock** companion it is verified only against the firmware source + a fake
stock-framed TCP server; an on-air run is pending (§7). Observed on-air, low
priority: ~a few seconds from REQ to injected RESPONSE (command lock/airtime),
and clients that retry the *same* timestamp are correctly dropped as replays.

### 4.1 Phase 2: Home Assistant value source (`home_assistant.py`)
- **Push via HA's WebSocket API** (`/api/websocket`, long-lived token) using
  `hass-client` (Apache-2.0, `aiohttp`): one `subscribe_entities` subscription
  for all mapped entity_ids. First event = snapshot (`a`: entity → compressed
  state `s`/`a`); then `c` diffs (`+` changed state/**partial** attributes,
  `-` removed attribute keys, merged into a full per-entity state) and `r`
  removals. Chosen 2026-09-29 by the user over the earlier stdlib REST poller
  (which needed a `poll_interval_seconds`). Rejected alternatives: the
  `homeassistant` PyPI package (the whole server, not a client);
  `homeassistant-api` (GPL-3.0, repo is MIT); MQTT (needs a broker).
  `hass-client` has **no auto-reconnect**: `HomeAssistantSource.run` owns
  connect → subscribe → wait, and reconnects with backoff (1 s … 60 s, reset once
  subscribed).
- **Cache, never fetch on the RF path.** `ProtocolRequestHandler` calls
  `SensorNode.telemetry_lpp` **synchronously** (`mesh_transport._on_get_telemetry`),
  so a background `HomeAssistantSource` (started/stopped by `SensorNode`) keeps a
  per-item cache current; providers read it. hass-client schedules the sync
  callback with `loop.call_soon`, so events are applied on the loop thread.
- **Unavailable ⇒ omit the item** (other items keep their channels, like firmware
  omitting an absent sensor): not yet received, absent from the snapshot
  (unknown entity) or removed, non-numeric state, unconvertible unit, out of LPP
  range, or the connection has been down longer than `max_age_seconds`. While
  subscribed, values don't age: HA pushes every change and marks dead sensors
  `unavailable` itself.
- Units are converted to each type's LPP unit (`UNIT_CONVERSIONS`, one table per
  type); `analog_input`/`generic_sensor` are unitless passthrough. Item `unit`
  overrides the entity's `unit_of_measurement` (required for attributes).
- `lpp_type` is optional for HA items: inferred per fetch from `device_class`
  (`DEVICE_CLASS_LPP_TYPES`); unmapped/missing class → unitless fallback
  (`fallback_lpp_type`: `analog_input`, else `generic_sensor` if out of ±327.67).
  Providers return `(lpp_type, value)`, and the
  payload budget counts inferred items at `MAX_ENTRY_SIZE`. Attribute items need
  an explicit `lpp_type`. Log on state change only, so a down HA doesn't flood
  the log.
- **Channels:** item `channel` (2..255, default 2) bundles readings like firmware
  (one sensor → one channel, several types). Same-type readings on one channel
  are allowed (user's call; firmware never emits them) and sent in config order —
  unverified how the MeshCore app displays duplicates. Readings are emitted
  grouped by channel.
- Token lives in the YAML config (or `HOME_ASSISTANT_TOKEN`); README tells users
  to `chmod 600` it and use a dedicated HA user. `/config.yaml` is git-ignored.

## 5. Repo layout

```
config.example.yaml      # commented example config (drift-checked against DEFAULTS)
Dockerfile               # python:3.14-slim, venv copied from a build stage, uid 1000, /config volume
compose.yaml             # ./config -> /config, HOME_ASSISTANT_TOKEN passthrough
pyproject.toml           # private app (Do Not Upload); console script `meshcore-ha-sensor`
uv.lock, .python-version # uv: pinned dependency versions, Python 3.14
meshcore_ha_sensor/
  config.py              # Settings: YAML file (+ env overrides), data_dir resolution
  cayenne_lpp.py         # dependency-free CayenneLPP encoder + type table
  sensors.py             # sensor-item model + value providers (random | home_assistant)
  home_assistant.py      # HA WebSocket feed (hass-client), unit conversion, cache
  telemetry.py           # telemetry LPP body (self GPS + items, permission-gated)
  node.py                # SensorNode: items, HA source, telemetry_lpp()
  mesh_transport.py      # CompanionRawTransport: dedicated SENSOR node via a companion
  main.py                # CLI entrypoint `meshcore-ha-sensor --config PATH`
tests/                   # pytest: cayenne, sensors, telemetry, node, config, main,
                         #   mesh_transport, home_assistant (fake HA WebSocket server)
scripts/                 # fetch-research.sh, smoke.py, check_lpp_parity.py
```

## 6. Config + running locally
- `meshcore-ha-sensor --config PATH` (default `./config.yaml`). Missing/invalid
  config → exit 2 with `configuration error: …`.
- `data_dir` (the generated identity) defaults to the config file's directory;
  a relative `data_dir` resolves against it, never the cwd.
- Unknown keys are a `ConfigError` (top level, `companion`, `home_assistant`,
  items: `config.ITEM_KEYS`), so typos and pre-0.5 keys are never silently ignored.
- Required: `companion.host` (port defaults to `5000`) and at least one item.
  There is no demo/offline mode (removed 2026-09-29 by the user, with the
  `LoopbackTransport`, the plaintext request path and `poll_interval_seconds`):
  REQ parsing is `openhop_core`'s, the node only builds the LPP body.
- `uv run scripts/smoke.py [config]` prints the telemetry a config would serve
  without a radio; `uv run meshcore-ha-sensor` runs `./config.yaml`.

## 7. On-air procedure with a stock companion
1. Flash a MeshCore `*_companion_radio_wifi` build (current release: needs CMD 65)
   with `WIFI_SSID`/`WIFI_PWD` set; note its IP (shown on the display, or from
   your router).
2. Config: `companion: {host: <ip>}` plus your `items`; run the app.
   Do not connect a phone app to this companion (single client, §4).
3. Expected logs: "connected to companion", "sent SENSOR advert". A
   "does not support CMD_SEND_RAW_PACKET" warning means the firmware is too old.
4. On the querying node (phone MeshCore app via a *different* companion / second
   node): the companion must know it. Expect "loaded N contact(s) from the
   companion" at connect; a node heard advertising afterwards logs "learned
   sender 0x..". If neither, have it **advertise once** (a REQ carries only the
   sender's 1-byte hash).
5. The node should appear as type **Sensor** with the configured `node_name`.
   Request telemetry: expect "answered telemetry REQ (N-byte response)" and the
   CayenneLPP items decode to the configured values. Replaying the same request
   must NOT produce a second response.

## 8. Conventions
- Tooling is uv only (no Makefile): `uv sync` (app + `dev` dependency group),
  `uv run pytest`, `uv run ruff check .`; `uv.lock` pins every dependency and the
  Docker build installs from it with `uv sync --locked --no-dev`. `.python-version`
  pins 3.14.
- Python ≥ 3.14, `ruff` (line-length 100, target py314), `pytest` (+ `pytest-asyncio`).
- Runtime deps: `openhop-core==1.1.3` (MeshCore codec: packets/crypto/identity/LPP),
  pinned so wire formats stay what was verified on-air; `PyYAML` for config;
  `hass-client` (+ `aiohttp`) for Home Assistant. The phase-1 telemetry core
  (`cayenne_lpp`, `sensors`, `telemetry`) stays import-light and is checked
  byte-for-byte against the authoritative encoder via
  `scripts/check_lpp_parity.py`.
- Do not commit `.research/` (git-ignored).

## 9. Open questions / TODO
- [x] ~~Run the on-air spike~~ — **done** (via openHop Repeater bridge): SENSOR
      advert + live telemetry query answered over real RF (EU/UK Narrow).
- [ ] Run §7 against a **stock** WiFi companion.
- [ ] Polish observed on-air: reduce REQ→RESPONSE latency (low priority; likely
      command lock + airtime, unmeasured).
- Same-timestamp retries are **intentionally dropped**: firmware does the same
  (`simple_sensor/SensorMesh.cpp:533`, `timestamp > from->last_timestamp`);
  answering them would weaken replay protection.
- [x] Phase 2: HA entity mapping — WebSocket push + cache (§4.1), unit/fake-HA
      tested and smoke-run through the real entrypoint.
- [ ] Run phase 2 against a live Home Assistant (real entities, token, units).
