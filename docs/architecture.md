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

`pipeline.py`, `room.py`, `profile.py` and `protocol.py` do no I/O. Tests drive them with synthetic packets.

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
