# Architecture

radarscope is one Python process. It owns the radar, processes every frame, and serves a browser app.

```
 IWR6843 (out-of-box demo)
      │  CLI UART 115200 (commands)      data UART 921600 (one packet per frame)
      ▼
 reader.py          child process: local, or `ssh host python3 -`
      │  stdout: <f8 host time><u4 length><packet>
      ▼
 sources.py         SensorSource | ReplaySource      one async iterator of records
      ▼
 engine.py          one stream at a time; switches profile, replay, live
      ├─ protocol.py   packet -> Frame (points, side info, complex azimuth heatmap)
      ├─ pipeline.py   Frame -> State (scene, targets, maps, chest-motion trace)
      ├─ room.py       Frame -> room model (live sensor only)
      ├─ recorder.py   raw records + JSON sidecar
      └─ subscribers   one bounded queue per WebSocket client
      ▼
 server.py          FastAPI: REST, /ws, /healthz, /metrics, static app
      ▼
 static/            index.html, app.js, styles.css, vendored plotly
```

## Modules

| Module | Responsibility | Depends on |
|---|---|---|
| `reader.py` | Talk to the radar: send the profile, frame the byte stream, stop the sensor. Self-contained so it can be piped over SSH. | pyserial |
| `profile.py` | Parse a profile, derive range bin and frame period, refuse an unsafe profile. | none |
| `protocol.py` | Packet layout of the mmWave SDK 3.x demo, and the record framing. | numpy |
| `sources.py` | Run the reader and yield records. Replay a recording. | `reader.py`, `protocol.py` |
| `pipeline.py` | Signal processing and the classifier. No I/O. | numpy |
| `room.py` | The accumulated room model. No I/O. | `pipeline.py` |
| `analysis.py` | Run a recording through the pipeline offline. | `pipeline.py` |
| `recorder.py` | Write recordings. | `protocol.py` |
| `engine.py` | The loop that joins everything, and stream switching. | all above |
| `server.py` | HTTP and WebSocket surface. | `engine.py`, FastAPI |
| `config.py`, `cli.py` | TOML config and the three commands. | all |

Added on 2026-12-14 (late):

| Module | Responsibility | Depends on |
|---|---|---|
| `designer.py` | Turn a request in physical terms into radar commands. | `profile.py` |
| `tracker.py` | Group the moving points and follow each body with a Kalman filter. No I/O. | numpy |
| `events.py` | The event bus of the service API: CloudEvents envelope, sequence, replay buffer, bounded subscribers. | none |
| `asyncapi.py` | The AsyncAPI description of the event stream. | `pipeline.py` |
| `scene.py` | The stored room scan, the radar's pose in it, the scan converter and the pose search. | numpy (trimesh for the converter only) |
| `static/service.js`, `static/scene3d.js` | The Service view and the canvas panels; the room scan as a mesh in the radar's frame. | – |

Added on 2026-12-16:

| Module | Responsibility | Depends on |
|---|---|---|
| `scene.py` (room plan) | A scan with named parts: rooms, furniture, doorways. The edits a person makes to a piece. Where a point of the radar's frame is on the plan (`locate`). The radar's room model on the plan (`fusion`). | numpy |
| `activity.py` | Follow tracks and still targets over time and return events: occupied, vacant, room, path, stay. No I/O. | `pipeline.py`, `scene.py` |
| `journal.py` | Number the events, append them to one file per day, keep the newest in memory, answer queries and the summary. | `activity.py` |
| `pgsink.py` | Follow the journal and push it into PostgreSQL with MobilityDB. `statements` (event to SQL) is pure; `PgDb` is the only code that needs psycopg. | `journal.py` |
| `static/twin.js` | The Live view: the room in 3D (three.js) and as a floor plan, the tools that edit the plan, the activity list. | `scene3d.js` |

Added on 2026-12-17:

| Module | Responsibility | Depends on |
|---|---|---|
| `rotor.py` | The pan rotor: `Schedule` (pure checks and tour order), `SerialLink` and `FakeLink` (the firmware's line protocol), `Rotor` (one command in flight, state from the firmware's events, the automatic tour with an injected clock, `pose()` for each frame). | pyserial |

**A turn is a pose change, not a configuration change.** The stored scene pose is the pose at 0 deg; the
rotor's angle is a runtime offset carried by each frame. No `config` event marks a turn: a consumer reads
`config` as a new stream. The engine instead starts a new pipeline window at each settled arrival
(`dwell_id`), because a turn changes the whole static scene the clutter removal and the still-target stage
learned. The room model and the activity journal stay valid by taking only settled frames at 0 deg.

**Derive, then store.** `activity.py` turns a frame's state into events and touches no file. `journal.py`
stores them and knows nothing about radar data. The engine joins the two in one line. A later consumer
(a database loader, a classifier of postures) reads the journal or the event stream and needs no change
in the loop.

**A sink follows the journal.** The database sink is not a second path beside the journal. It reads the
journal after the highest entry the database holds. The radar loop only sets a flag. A second sink (a
message queue, another database) is one more follower of the same journal and needs no change in the loop.

**The app draws only what changed.** The Live view has one WebGL picture and one canvas. A radar frame
updates one point buffer and a few small objects. The fixed layers of the plan are drawn once into their
own canvas. The WebGL picture is drawn at most 30 times per second and not at all while nothing changes.
The plots of the Signals view are made when that view is first opened. Measured on 2026-12-16 against the
live radar: the old Live view (a plotly 3D scene with a 60,000-vertex mesh) blocked the browser's main
thread for 3.6 s of 20 s in 65 tasks of up to 99 ms.

**Two streams, one loop.** The app's WebSocket (`/ws`) carries everything the app draws, maps included.
The service API (`/api/v1/events`, `/api/v1/ws`) carries CloudEvents for other programs. Both are fed by
the same line of the engine loop, so they cannot disagree.

**The still-target stage runs beside the loop.** It needs 23 to 53 ms once per second. On a live stream the
engine hands it the window copy in a worker thread and takes the result at a later map update. A replay
and the offline analysis compute it in line, so their results do not depend on timing.

**The frame budget is checked in one place.** `profile.parse_profile` is the only way a profile enters
the service (packaged, designed, raw, or from a file), and it refuses a frame that does not fit.

`pipeline.py`, `tracker.py`, `room.py`, `profile.py` and `protocol.py` do no I/O. Tests drive them with synthetic packets.

## Decisions

**The reader is a separate process.** It is the only code that must run beside the radar, and it needs only
Python and pyserial. The same file runs locally (`python -u -`) and over SSH (`ssh host python3 -u -`), so
there is one code path for both. When its stdout closes, it sends `sensorStop`. The service stops the radar
by closing the pipe.

**One stream at a time.** The radar has one pair of serial ports, and the reader opens them exclusively.
The engine holds one source. A profile switch or a replay closes the running stream first. A replay returns
to the live sensor when the recording ends.

**The firmware does not remove clutter.** The complex azimuth heatmap is a zero-Doppler product. With
firmware clutter removal on, it is all zeros. The pipeline removes the static part across frames instead.
A side effect is Doppler leakage in the demo's point list, which the pipeline filters
(see `signal-processing.md`).

**The classifier is a set of stated rules.** There is no trained model. Each rule has a threshold in
`pipeline.Settings`, and each threshold can be set in the config file.

**A replay never feeds the room model.** The room model describes the room the radar looks at now.

**The room model is kept on disk, one file per profile.** It grows for as long as the radar runs, so a
restart must not empty it. The two profiles detect with different thresholds, so their frame shares do not
mix. A file made with another range geometry is ignored. The names people give to places live in their own
file and survive a reset of the model.

**Demo mode is a source, not a mode of the engine.** `DemoSource` loops a recording with the current time
and a continuous frame number. The engine cannot tell it from the sensor, so every feature works in a demo.

**A slow browser never blocks the radar.** Each WebSocket client has a queue of four messages. When it is
full, the oldest message is dropped.

**No build step for the app.** One ES module and one stylesheet, served as files. plotly is vendored, so
the app loads nothing from another origin and works on a network without Internet access.

**Reading is open, changing can be closed.** With a token configured, every POST and DELETE needs the
header `X-Radarscope-Token`. GET and the WebSocket stay open, because the stream holds no credential and a
wall display must work without a login.

## Data formats

**Record** (reader pipe and `.bin` recordings): `<f8 host_unix_time><u4 nbytes>` and then the raw demo
packet. The host time is the time the reader finished the packet.

**Sidecar** (`.json` beside a recording): `label`, `note`, `source`, `profile_name`, `profile` (full text),
`started_unix`, `stopped_unix`, `frames`, `lost_frames_at_start`, `lost_frames_at_end`, `scenes` (each scene
change with its time), `file`.

A recording stores the raw packets, not the processed result. A later version of the pipeline can
re-process every old recording.
