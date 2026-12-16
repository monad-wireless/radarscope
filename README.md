# radarscope

Realtime viewer, presence classifier, room model and recorder for a TI IWR6843 that runs the mmWave SDK 3.5
out-of-box demo. It reads the demo's UART stream, shows what the radar detects in a browser app, labels the
scene on every frame, and stores raw captures that it can replay.

Built on 2026-12-14 for the IWR6843LEVM on `monad-radar01`. Every threshold and every result comes from one
evening of captures in one living room. Read "What it can and cannot do" before you rely on a label.

## Quick start

```bash
uv sync
uv run radarscope serve --ssh monad@monad-radar01.local    # radar on another host: needs only Python + pyserial there
uv run radarscope serve --config deploy/radarscope.host.toml   # radar on this host
uv run radarscope serve --replay recordings/<file>.bin     # no radar: play a recording once
uv run radarscope serve --demo recordings                  # no radar: loop recordings as if they were the sensor
```

Open `http://127.0.0.1:8765`. With Docker instead: `docker compose up -d` (see `compose.yaml`).

Other commands:

```bash
uv run radarscope record --label empty-room --seconds 60   # record without the app
uv run radarscope analyze recordings/<file>.bin            # offline classification, JSON
uv run --extra scan radarscope scan room.glb --pose 1.45 -1.3 0.05 0   # a 3D scan of the room as the background
uv run pytest                                              # tests, no radar needed
uv run ruff check .
uv run python tests/smoke_image.py --image radarscope:test # after `docker build -t radarscope:test .`
```

## The app

| View | What it shows | Actions |
|---|---|---|
| Live | Scene label with a plain sentence, a 5-minute timeline, a people estimate. The room plan in 3D and as a floor plan with the radar's data on both: points, moving bodies, still targets, walks from the journal, stay cells. The activity list and the totals of the last 24 hours. It needs a room plan (`radarscope scan plan.glb`) | Record (button or key R), camera presets, layers. Right-click a piece of furniture, the floor or the radar for its tools: rename, re-class, turn, hide, put the radar here. Edit: drag the radar, its turn handle or a piece on the plan |
| Signals | The plots of the radar's own frame: tracks map, speed over time, the still-people and change maps, range over time, the slow-motion trace, targets | Switch the maps |
| Recordings | Every recording with its note | Start, stop, summary, replay, download, delete |
| Service | The designer: say what you need (reach, speed step, frame rate, outputs) and see what the radar gives and where a frame's time goes. The live event stream as a client sees it | Apply a configuration, pick event types, copy client code |
| System | Stream state, version, the running profile, the classifier rules, known limits | Switch the radar profile, reset the room model |

The top bar shows the age of the picture. The activity journal (`docs/api.md`) is a file of JSON lines per
day on the service host: walks with their line on the floor, and stays with their place and length.

## Radar as a service

Other programs use `/api/v1/`: send a configuration, receive a stream of labels.

```bash
# ask for 8 m reach at 5 frames/s; the service designs the chirp and refuses what would halt the radar
curl -X PUT http://monad-radar01.local:8765/api/v1/config -H 'content-type: application/json' \
  -d '{"spec": {"max_range_m": 8, "range_resolution_m": 0.08, "frame_rate_hz": 5}}'
# labels once per second (scene, people estimate, tracks, still targets, quality), as CloudEvents
curl -N 'http://monad-radar01.local:8765/api/v1/events?types=labels,config'
```

`docs/api.md` has the contract. Machine-readable: `/openapi.json` (control) and `/api/v1/asyncapi.json`
(stream).

## What it can and cannot do

Measured on 2026-12-14, one room, one person:

| Question | Result |
|---|---|
| A person who walks | Detected by the demo in 81 % of frames (100 ms frames, firmware clutter removal on). In `presence_8hz` the tracker held one main track through 18 s of movement. The number of people was not recorded, so the people estimate is not validated. |
| Speed | 0.126 m/s steps in `presence_8hz` (0.81 m/s in the first profile). |
| Delay | A frame is about 80 ms old when its last byte arrives (19 ms chirps, 7 ms processing, 54 ms UART), plus 3.5 ms in the service (median). `low_latency`: about 16 ms plus 2 ms, empty room. |
| A person who sits or stands still | Detected as a still target: 100 % of classified frames (seated, 2.3 m, 103 s) and 95 % (standing, 2.2 m, 75 s). |
| Breathing | Not confirmed. The strongest still target (2.3 m) shows no repeating motion. A motion that repeats 21 to 23 times per minute shows about 1 m behind it, in 61 % of the updates of a 6 minute recording. That fits a person who leans back (knees near, chest farther). Nobody checked it against a breath count or a breath hold. |
| The static room | About 50 steady reflectors at CFAR 6 dB, reached in 30 s; more time adds none. All 26 of the steadiest came back within 0.15 m in a second capture. Sharp in distance (4.4 cm), coarse in direction (15° by 58°). |
| The ceiling | A candidate 1.99 m above the radar, the same in two captures. Not checked with a tape measure. |

Not measured: an empty room in the presence profile (so the false-alarm rate of "still presence" is
unknown), more than one person, any distance beyond 5 m. The left/right and up/down signs of the axes are
not verified, and the angles are not calibrated.

## Safety of the radar firmware

- One frame (chirps + processing + UART output) must fit its period. Two profiles that did not fit halted
  the firmware, and only the reset switch (S2) recovered it. A USB port power cycle from the host did not.
  radarscope refuses a profile over 90 % of its period, from every entry point.
- Only one process can read the radar. Stop the service before you use another capture tool.

## Documentation

| File | Content |
|---|---|
| [docs/architecture.md](docs/architecture.md) | Modules, data flow, design decisions, file formats |
| [docs/signal-processing.md](docs/signal-processing.md) | What is computed, each threshold, the evidence, the radar configuration levers |
| [docs/api.md](docs/api.md) | REST endpoints, the WebSocket messages, metrics |
| [docs/operations.md](docs/operations.md) | Hardware setup, deployment, configuration, security, troubleshooting, release |
| [CHANGELOG.md](CHANGELOG.md) | Versions |

## Deployment

| Way | Where it is defined |
|---|---|
| systemd unit on a radar host | Ansible role `infra/ansible/roles/radarscope` in monad-knowledge |
| Container | `Dockerfile`, `compose.yaml`, image `ghcr.io/monad-wireless/radarscope` |
| Manual | `deploy/radarscope.host.toml` with `radarscope serve --config` |

The service has no user accounts. Viewing is open. Set `[server] token` or `RADARSCOPE_TOKEN` to require a
token for every change (record, replay, profile switch, delete).

## Layout

```
src/radarscope/            package: reader, sources, protocol, profile, designer, pipeline, tracker, room,
                           analysis, recorder, events, asyncapi, engine, server, config, cli
src/radarscope/profiles/   radar profiles (presence_8hz, presence_5hz, room_scan, doppler_3hz, low_latency)
src/radarscope/static/     the app and vendored plotly
deploy/                    config files for the manual start and for the container
docs/                      documentation
tests/                     synthetic packets only; smoke_image.py tests the container image
.github/workflows/ci.yml   lint, tests, image, release
recordings/                local captures, not tracked
```

## License

GPL-2.0-only, the same as `csi-reduce`. See [LICENSE](LICENSE). The vendored plotly bundle keeps its own
MIT license (`src/radarscope/static/vendor/VENDORED.md`).
