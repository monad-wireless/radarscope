# API

Base URL: `http://<host>:8765`. All bodies are JSON. FastAPI also serves an interactive reference at
`/docs` and the schema at `/openapi.json`.

**Access.** GET requests and the WebSocket are open. When the service has a token, every POST and DELETE
needs the header `X-Radarscope-Token: <token>`. Without it the answer is `401`. `GET /api/system` reports
`token_required`.

**Errors.** `{"detail": "<plain sentence>"}` with status 401 (token), 404 (unknown recording or profile),
409 (the action does not fit the current state) or 422 (invalid body).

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

**`status`**, when a stream ends: `{"type": "status", "status": {...}}`.

A client that reads too slowly loses the oldest messages. It never slows the service.
