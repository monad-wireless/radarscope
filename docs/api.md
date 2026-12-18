# API

Base URL: `http://<host>:8765`. All bodies are JSON. FastAPI also serves an interactive reference at
`/docs` and the schema at `/openapi.json`.

**Access.** GET requests and the WebSocket are open. When the service has a token, every POST and DELETE
needs the header `X-Radarscope-Token: <token>`. Without it the answer is `401`. `GET /api/system` reports
`token_required`.

**Errors.** `{"detail": "<plain sentence>"}` with status 401 (token), 404 (unknown recording or profile),
409 (the action does not fit the current state) or 422 (invalid body).

## Service API v1: send a configuration, receive a stream

This is the stable surface for other programs. The paths below `/api/v1/` keep their meaning: a change
that breaks a client gets a new prefix and a new event type suffix (`.v2`). The other endpoints on this page
serve the app and can change with it.

| Convention | Where it is used |
|---|---|
| OpenAPI 3.1 | The control endpoints, at `/openapi.json` (interactive at `/docs`) |
| AsyncAPI 3.0 | The event stream, at `/api/v1/asyncapi.json` |
| CloudEvents 1.0, structured JSON, with the `sequence` extension | Every event |
| Server-Sent Events (WHATWG HTML) with `Last-Event-ID` | `/api/v1/events` |
| RFC 9457 problem details (`application/problem+json`) | Errors of `/api/v1/` |
| `ETag` and `If-Match` (RFC 9110) | The configuration |
| RFC 3339 timestamps | `time` of every event |

### Configuration

There is one radar, so there is one configuration. The last accepted `PUT` wins.

| Request | Body | Answer |
|---|---|---|
| `GET /api/v1/capabilities` | – | The device limits, the request fields with their ranges and defaults, the packaged profiles with their numbers, the event types, the label vocabulary |
| `GET /api/v1/config` | – | The running configuration (below). Header `ETag: "<id>"` |
| `POST /api/v1/config/validate` | a request | Always `200`: `{"valid", "problems", "notes", "config"}`. The radar is not touched |
| `PUT /api/v1/config` | a request | `202` and the configuration. The sensor restarts in about 3 s. `422` problem with `problems[]` when the radar cannot run it, `409` while a recording runs, `412` when `If-Match` names another id, `401` without the token |

A request holds exactly one of three fields:

```json
{"profile": "presence_8hz"}
{"spec": {"max_range_m": 8, "range_resolution_m": 0.08, "frame_rate_hz": 5, "speed_resolution_ms": 0.25}}
{"cfg": "sensorStop\nflushCfg\n..."}
```

`spec` says what the client needs, in physical terms, and the service designs the chirp
(`designer.py`). Every field is optional:

| Field | Default | Meaning |
|---|---|---|
| `max_range_m` | 4.5 | Farthest distance of interest. 80 % of the sampled range is usable |
| `range_resolution_m` | 0.044 | Range bin. 0.044 m is the finest this device gives |
| `max_speed_ms` | 4.0 | Fastest radial speed without ambiguity |
| `speed_resolution_ms` | 0.13 | Speed bin. The loop count is a power of 2 from 16 to 128 |
| `frame_rate_hz` | 8.0 | Frames per second |
| `points` | true | Detections. Needed for movers, tracks and the speed row |
| `azimuth_heatmap` | true | Needed for still people and the room image |
| `range_doppler_heatmap`, `range_profile` | false | More outputs. The heatmap is large and limits the frame rate |
| `clutter_removal` | `"host"` | `"firmware"`: the radar sends movers only. Still people are then not available |
| `cfar_db` | 15 | Detection threshold |
| `second_peak` | 0.5 | Second direction per range bin from this share of the first |

A configuration object: `id` (content hash of the commands, 12 hex digits), `name`, `origin`
(`packaged`, `designed` or `raw`), `spec` and `notes` (designed only: what was rounded), `cfg`, and
`derived`: `range_bin_m`, `range_bins`, `max_range_m`, `usable_range_m`, `speed_bin_ms`, `speed_bins`,
`max_speed_ms`, `frame_rate_hz`, `outputs`, `labels` (which labels this configuration can give),
`budget_ms` (`chirps`, `processing`, `uart`, `total`, `load`) and `radar_cube_kb`.

**Why a configuration is refused.** One frame is chirps + processing on the radar + UART output. When it
does not fit the frame period, the firmware halts and only the reset switch brings it back. The service
refuses a configuration whose estimate passes 90 % of the period, with 150 points per frame assumed. It
also refuses what the device cannot do: a radar cube over 768 kB, a ramp outside 60 to 64 GHz, a loop
count that is not a multiple of 4, chirps over 50 % of the period.

### Events

`GET /api/v1/events` (Server-Sent Events) and `WS /api/v1/ws` carry the same events.

| Query | Meaning |
|---|---|
| `types=labels,config` | Event types to receive. Default: `config,labels,status,activity`. `frame` (one event per radar frame) and `rotor` come only on request |
| `after=<sequence>` | Send what the service still holds after that sequence (SSE: the `Last-Event-ID` header does the same, and a browser `EventSource` sends it by itself) |

```json
{"specversion": "1.0", "id": "693f2a11-481", "sequence": "481", "source": "/radarscope/monad-radar01",
 "type": "dev.radarscope.labels.v1", "time": "2026-12-14T21:55:31.204Z",
 "datacontenttype": "application/json", "data": {"scene": "moving", "people": 1, "...": "..."}}
```

| Type | When | Data |
|---|---|---|
| `config` | At every stream start, and first to every new subscriber | The configuration object, `mode`, `source` |
| `labels` | Once per second | `t`, `frame_number`, `config_id`, `mode`, `ready`, `scene`, `people`, `tracks[]`, `parked[]`, `still[]`, `quality` |
| `frame` | Every radar frame | `t`, `frame_number`, `config_id`, `scene`, `people`, `points[]`, `tracks[]`, `doppler[]`, `service_ms` |
| `status` | When a stream ends or fails | The stream status object |
| `activity` | An entry of the activity journal | See "Activity journal" |
| `rotor` | A change of the pan rotor (only with a rotor) | The rotor pose (below) plus `reason`, `target_deg`, `cmd`, `mode`, `tours`, `next_move_t`, `connected`, `error` |

With a rotor, `frame` and `labels` also carry `rotor`: `deg` (firmware angle, 0 = the stored scene pose),
`turn_deg` (counter-clockwise from above), `moving`, `settled`, `home` (settled at 0 deg), `dwell_id` (a new
value starts a new pipeline window), `homed`, `phase`. Rotate a frame's coordinates by `turn_deg` before you
place them with the stored pose.

What a client can rely on:

- `sequence` grows by one per event of the service process, over all types. A subscriber that filters
  types sees gaps by design, so check order, not density, unless you subscribe to everything.
- A client that reads too slowly loses the oldest events, never the newest. The radar loop never waits.
- The service keeps the last 300 `labels` and `status` events and the current `config`. `frame` events
  are not kept.
- A configuration change does not close the stream. A `config` event marks the boundary and every
  later event carries the new `config_id`.
- `id` is `<start time of the service, hex>-<sequence>`, so it stays unique over a restart.
- SSE sends a comment line every 10 s without events, so a proxy does not close the connection.

Label fields: a track has `id`, `x`, `y`, `z`, `vx`, `vy`, `speed_ms`, `radial_ms`, `range_m`,
`azimuth_deg`, `z_lo`, `z_hi`, `points`, `age_s`, `coasting`, `shadow`. A still target has `x`, `y`,
`range_m`, `azimuth_deg`, `strength_db`, `dwell_s`, `repeat_per_min`, `repeat_score`. `people` is the
tracks that are not shadows, plus the still targets and parked places that no track is near. Nobody
checked it against a head count. `docs/signal-processing.md` says how each label is made.

| Request | Answer |
|---|---|
| `GET /api/v1/labels` | The newest `labels` event, for a client that polls. `503` problem before the first one |
| `GET /api/v1/stats` | Events emitted and dropped, subscribers, the service delay (p50, p95, max over the last 600 frames), the radar's own timing of the last frame |

### Rotor

Only when the service has a pan rotor (`[rotor] enabled = true`); else every path answers `404`. Writes need
the token. Moves are asynchronous: the answer is `202` and the state, and the `rotor` events say when the
rotor stands still. Errors are problem details: `503` not connected, `409` not homed or busy, `422` a request
the rotor cannot run (`problems[]` for a schedule), `412` a stale `If-Match`, `504` no answer from the board.

| Request | Body | Answer |
|---|---|---|
| `GET /api/v1/rotor` | – | `connected`, `homed`, `moving`, `deg`, `target_deg`, `phase`, `dwell_id`, `tours`, `next_move_t`, `busy`, `pose`, `counters`, `schedule`, `schedule_origin` (`config` or `stored`), `firmware`. Header `ETag` of the schedule |
| `PUT /api/v1/rotor/schedule` | a schedule | `200` and the state. Kept on disk; wins over the config file |
| `DELETE /api/v1/rotor/schedule` | – | Back to the schedule of the config file |
| `POST /api/v1/rotor/home` | – | `202`. A running tour starts again from home afterwards |
| `POST /api/v1/rotor/goto` | `{"deg": 30}` | `202`. The schedule switches to `manual` |
| `POST /api/v1/rotor/stop` | – | `200`. Stops the move; the schedule switches to `manual` |

| Schedule field | Default | Meaning |
|---|---|---|
| `mode` | `manual` | `manual`: API commands only. `sectors`: tours of the sectors |
| `sectors` | `[-60, 0, 60]` | Angles of one tour, \|deg\| ≤ 165 |
| `order` | `pingpong` | `pingpong`: every other tour backwards, the end sector is not visited twice. `cycle`: always as listed |
| `dwell_s` | 60 | Still time at each sector after settling. At least `min_window_s` (12 s) |
| `settle_s` | 1 | After a move, before frames count as still |
| `cycle_every_s` | 0 | 0: tours back to back. > 0: rest at `rest_deg` and start one tour every this many seconds |
| `rest_deg` | 0 | Where the rotor waits between tours |
| `home_every_cycles` | 20 | Home again after this many tours; 0: only when the angle is unknown |
| `hold_while_tracking_s` | 0 | > 0: stay on a sector while a body is tracked, up to this much longer |

### Delay

| Stage | presence_8hz (measured 2026-12-14, one person in view) | low_latency (empty room) |
|---|---|---|
| Chirps | 19.2 ms | 9.6 ms |
| Radar processing | 7.0 to 7.4 ms | 4.1 ms |
| UART output | 54 to 55 ms | 2.3 ms |
| Service (last byte at the host to the event) | p50 3.5 ms, p95 5.2 ms | p50 2.0 ms, p95 3.8 ms |

The radar stages come from the radar's own statistics, the service stage from `/api/v1/stats`. The network
and the client are not in the table. The UART is the largest stage: a configuration without a heatmap is
the way to a fresh picture.

## Health and metrics

| Request | Answer |
|---|---|
| `GET /healthz` | `200 {"up": true, "error": null, "version": "..."}` while frames arrive. `503` with the same body otherwise. |
| `GET /metrics` | Prometheus text format. See the table below. |

| Metric | Type | Meaning |
|---|---|---|
| `radarscope_info{version,profile,mode}` | gauge | Always 1 |
| `radarscope_up` | gauge | 1 while frames arrive from the live sensor. 0 in a replay. |
| `radarscope_frame_rate_hz` | gauge | Frames per second over the last 2 s |
| `radarscope_frames_total` | counter | Frames processed since the service started |
| `radarscope_lost_frames` | gauge | Frame numbers the stream skipped, this stream |
| `radarscope_bad_packets_total` | counter | Packets the parser dropped |
| `radarscope_stream_starts_total` | counter | Streams opened (starts, profile switches, replays) |
| `radarscope_stream_errors_total` | counter | Streams that ended with a reader error |
| `radarscope_recording` | gauge | 1 while a recording runs |
| `radarscope_scene{scene}` | gauge | 1 for the current scene on the live sensor, else 0 |
| `radarscope_targets{kind}` | gauge | Classified targets, `moving` and `still` |

## State

| Request | Answer |
|---|---|
| `GET /api/status` | The stream status (below) plus `scene`, `ready`, `lost_frames`, `targets` |
| `GET /api/system` | `version`, `token_required`, `status`, `counters`, `profiles`, `profile` (name, text, range bin, frame period, range bins, maximum range), `settings` (every classifier threshold), `recording_dir` |

Stream status object:

| Field | Meaning |
|---|---|
| `source` | `serial:<port>`, `ssh://<host>` or `replay:<file>` |
| `mode` | `live` or `replay` |
| `profile` | Name of the running profile |
| `up` | Frames arrive |
| `error` | Last stream error, or null |
| `fps` | Frames per second over the last 2 s |
| `bad_packets` | Packets the parser dropped |
| `replay_file` | The recording that plays, or null |
| `recording` | File name of the running recording, or null |

## Control

| Request | Body | Effect | Refused when |
|---|---|---|---|
| `POST /api/live` | `{"profile": "presence_5hz"}` | Switch the sensor to that profile, or leave a replay. Takes about 3 s. | Unknown profile (404). A recording runs (409). |
| `POST /api/record/start` | `{"label": "...", "note": "..."}` | Start a recording. Answer: `{"file": "..."}` | Not live, or a recording runs (409). Empty label (422). |
| `POST /api/record/stop` | none | Stop it. Answer: the sidecar without the profile text. | No recording runs (409). |
| `POST /api/room/reset` | none | Empty the room model of the running profile. | – |

## Recordings

| Request | Answer |
|---|---|
| `GET /api/recordings` | List, newest first: `name`, `bytes`, `label`, `note`, `started_unix`, `seconds`, `frames`, `profile`, `has_sidecar`. The running recording is not listed. |
| `GET /api/recordings/{name}/analysis` | Offline classification: `frames`, `lost_frames`, `seconds`, `scene_share`, `timeline`, `still_range_m_median`, `breath_estimates`, `breath_per_min_p10_p50_p90`, `breath_quality_median`. The first 12 s are not classified. |
| `GET /api/recordings/{name}/file` | The raw records (`application/octet-stream`). |
| `POST /api/recordings/{name}/replay` | Play it through the pipeline. The stream returns to the live sensor at the end. |
| `DELETE /api/recordings/{name}` | Remove the recording and its sidecar. Refused (409) while it records or plays. |
| `GET /api/archive?limit=48` | The continuous archive: `enabled`, `dir`, `segment_minutes`, `max_days`, `max_gb`, `min_free_gb`, `segments`, `bytes`, `oldest`, `newest`, `writing`, `free_bytes`, `removed`, `error`, and `items` (the newest `limit` closed files, in the shape of the recordings list). A file name from `items` works in the four `/api/recordings/{name}` calls. |

`{name}` must be a file name from the list. Any other value answers 404.

## Room model

`GET /api/room`

| Field | Meaning |
|---|---|
| `profile`, `frames`, `seconds` | What the model was built from |
| `image.db` | Rows = range bins, columns = directions. Integer dB over the image median, 0 to 60. Null before the first frame. |
| `image.ranges`, `image.sin` | Range in m per row, sine of the azimuth per column. x = range × sin, y = range × sqrt(1 − sin²). |
| `started_unix` | When this model started to collect |
| `reflectors[]` | `x`, `y`, `z` (m), `range_m`, `az_deg`, `el_deg`, `sd_az`, `sd_el` (spread of the detections, degrees), `snr` (dB), `share` (of frames) |
| `ceiling` | Null, or `height_m`, `low_m`, `high_m`, `snr`, `el_deg`, `reflectors` (count). A candidate, not a detection. |
| `walked[]` | `[x, y, z, count]` per cell of `voxel_m` |
| `dwell[]` | `[x, y, seconds]` per floor cell that held a still target for 10 s or more |
| `annotations[]` | `id`, `label`, `x`, `y`, `z`, `created_unix`: the names people gave to places |

| Request | Body | Effect |
|---|---|---|
| `POST /api/room/reset` | none | Empty the model of the running profile and remove its file. The names stay. |
| `POST /api/room/annotations` | `{"label": "couch", "x": 0.2, "y": 2.3, "z": -0.4}` | Name a place. Answer: the stored item. |
| `DELETE /api/room/annotations/{id}` | none | Remove a name. 404 when it does not exist. |

## Room scan

A 3D scan of the room is the background of both 3D views. `radarscope scan <file>` stores it
(`docs/operations.md`). The scan stays in its own frame, metres, Z up. The pose says where the radar is in
that frame, and the app moves the mesh into the radar's frame.

| Request | Answer |
|---|---|
| `GET /api/scene` | `present`, and with a scan: `version`, `source`, `cell_m`, `vertices`, `faces`, `min`, `max` (scan frame), `pose` |
| `GET /api/scene/mesh` | `{"version", "v", "f", "c"}`: vertices in millimetres, faces, colours (0 to 255), each a flat list of integers. `404` without a scan |
| `PUT /api/scene/pose` | Body and answer: `{"x", "y", "z", "yaw_deg", "mirror"}`. `yaw_deg`: the boresight on the floor plane, from the scan's +Y axis toward +X. `mirror`: the radar's +x axis points to the left of its boresight |

A scan point p is shown at (d · s, d · b, d_z), with d = p − position, b the boresight and s the sideways
axis.

### Room plan

A scan file whose objects have room-plan names (`Wall_0`, `Floor_Kitchen`, `sofa_rect_0`: a RoomPlan
export, for example from Polycam) is kept as named parts. `GET /api/scene` then has `structured: true`,
`parts[]` (`name`, `kind` wall | door | floor | ceiling | furniture, `category`, `label`, `room`, `min`,
`max`, `hidden`, `edited`) and `rooms[]` (`name`, `area_m2`, `floor_z`, `ceiling_z`). The mesh has `p`: the
part index of each face. The Live view needs a room plan.

| Request | Answer |
|---|---|
| `GET /api/scene/plan` | The floor plan in the plan's frame: `rooms[]` with `triangles` (6 numbers each), `parts[]` with `hull` (outline on the floor), `z`, `edit`, and for a wall `triangles` (its foot) and `openings[]` (`kind` doorway or window, `width_m`, `from`, `to`). `404` without a room plan |
| `GET /api/scene/fusion` | The radar's room model on the plan at the stored pose. `reflectors[]`: `match` surface, edge or none, `part`, `point`, `range_gap_m`, `chance`. `surface_share` against `chance_share` (what a pose with no relation to the room scores). `floor.walked` and `floor.dwell`: shares `free`, `furniture`, `outside`, `by_room`, `by_part`. About one second of work: do not poll it |
| `PUT /api/scene/parts/{name}` | Change one piece of furniture. Body, every field optional: `dx`, `dy` (m from the scanned place), `yaw_deg` (turn about its centre), `label`, `category`, `hidden`. Answer: the part. The stored scan is not changed: the edits are in `_state/scene-edits.json`. `404` for a part that is not furniture |
| `DELETE /api/scene/parts/{name}` | Remove the edits of one piece |

## Activity journal

The service derives events from the frames of the live sensor and keeps them, one line of JSON per event,
in `<recording dir>/_state/events/YYYY-MM-DD.jsonl` (UTC day). A replay writes nothing.

| Kind | When | Fields beside `seq`, `t`, `kind` |
|---|---|---|
| `occupied` | The people estimate left zero | `people` |
| `vacant` | The people estimate stayed at zero for 60 s (`t` is the start of that time) | – |
| `room` | A track held another room of the plan for 8 frames | `track`, `room`, `came_from`, `xy` |
| `path` | A track ended, and it was 0.5 m or longer | `track`, `start`, `duration_s`, `length_m`, `mean_speed_ms`, `rooms`, `came_from`, `to`, `height_vs_radar_m`, `line` (`[x, y, seconds]`), `pose` |
| `stay_start` | A still target held one place for 10 s | `since`, `at`, `arrived_by` (the track that ended there) |
| `stay_end` | That place had no still target for 20 s | `since`, `duration_s`, `at`, `arrived_by`, `arrived_height_vs_radar_m`, `repeat_per_min`, `repeat_share`, `strength_db`, `pose` |

A place (`at`, `came_from`, `to`) is `room`, `piece`, `label`, `on` (on the piece, or within 0.45 m of it)
and `xy` in the plan's frame. Without a room plan the names are null and `xy` is in the radar's frame.

The events describe detections. A path can be an echo, and a stay can be an object that moves a little.
No event says who a body is, and none is a posture or an activity class.

| Request | Answer |
|---|---|
| `GET /api/activity?limit=100&since=<unix>&kinds=path,stay_end&lines=false` | `events` newest first (from memory: the newest 5000), `counts` since the service started, `write_errors`, `directory`, `database` (null without a database: else `source`, `floor`, `connected`, `cursor`, `lag_events`, `pushed`, `rejected`, `errors`, `last_error`, `halted`). `lines=true` adds the `line` of each path |
| `GET /api/activity/summary?hours=24` | `paths`, `path_length_m`, `stays[]` (`place`, `room`, `piece`, `stays`, `seconds`), `moves[]` (`move`, `count`), `open_stays[]` |

The same events go out on the service API as CloudEvents of type `dev.radarscope.activity.v1`, and in a
`frame` message of `/ws` as `activity` (without `line`) in the frame that caused them.

## WebSocket `/ws`

The server sends. The client sends nothing.

**`hello`**, on connect and at every stream start:

```json
{"type": "hello", "grid": {"x0": -3.0, "y0": 0.0, "step": 0.1, "nx": 61, "ny": 51},
 "frame_rate_hz": 5.0, "range_bin_m": 0.0441,
 "range_axis": {"first_m": 0.5291, "step_m": 0.0441, "n": 101},
 "settings": {"moving_points_min": 5, "micro_db": 18.0, "acf_min": 0.7, "window_s": 24.0,
              "quiet_s": 4.0, "r_min_m": 0.5, "r_max_m": 5.0, "point_speed_min": 0.4},
 "status": {"...": "stream status object"}}
```

**`frame`**, one per radar frame:

| Field | Meaning |
|---|---|
| `t` | Host time of the frame (Unix seconds) |
| `frame_number`, `lost_frames` | The radar's counter, and the gaps in it since the stream started |
| `scene` | `empty`, `still_presence`, `still_breathing`, `moving` or `scan` |
| `ready` | False in the first 12 s of a stream |
| `targets[]` | `kind` (`moving` or `still`), `range_m`, `azimuth_deg`, `x`, `y`, `z` (null for still), `strength` (points per second, or dB), `breath_per_min`, `breath_quality`. Moving only: `z_lo`, `z_hi`, `width` (body extent, m), `trail` (`[x, y, z]` of the last 30 s, oldest first). Still only: `dwell_s`. |
| `points[]` | `[x, y, z, speed, snr, moving]`. Coupling and leakage points are removed. |
| `maps` | About once per second, else null. `activity` and `micro` (absent while a mover is present): rows = y, columns = x on `grid`, integer dB over the map median. `range_activity` and `range_micro` (absent with `micro`): one value per range bin of `range_axis`, the strongest direction. |
| `breath` | With `maps`, for the still target whose motion repeats best: `wave` (unit peak), `dt`, `range_m`, `azimuth_deg`, `rate`, `quality`. Else null. |
| `status` | Stream status object |
| `tracks[]`, `parked[]`, `people` | As in the `labels` event of the service API, and each track with its `trail` (`[x, y]`, 30 s) |
| `doppler[]` | Per speed bin, the summed SNR (dB) of the moving points. `hello.speed_axis` gives `step_ms`, `n` and `moving_from_ms` |
| `radar` | The radar's timing of its last frame: `processing_ms`, `uart_ms`, `slack_ms` (time left in the frame), `temp_c` |
| `service_ms` | Delay inside the service for this frame. Null in a replay |

`hello` also carries `speed_axis` and `config` (the configuration object of the service API). `maps` can
hold `range_doppler` (rows = range bins of `range_axis`, columns = speed bins, dB over the median) when the
profile sends that heatmap.

**`status`**, when a stream ends: `{"type": "status", "status": {...}}`.

A client that reads too slowly loses the oldest messages. It never slows the service.
