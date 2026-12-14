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
uv run radarscope serve --replay recordings/<file>.bin     # no radar: play a recording
```

Open `http://127.0.0.1:8765`. With Docker instead: `docker compose up -d` (see `compose.yaml`).

Other commands:

```bash
uv run radarscope record --label empty-room --seconds 60   # record without the app
uv run radarscope analyze recordings/<file>.bin            # offline classification, JSON
uv run pytest                                              # tests, no radar needed
uv run ruff check .
uv run python tests/smoke_image.py --image radarscope:test # after `docker build -t radarscope:test .`
```

## The app

| View | What it shows | Actions |
|---|---|---|
| Live | Scene label with a plain sentence, a 5-minute timeline, the 3D point scene, a top-view map, the chest-motion trace, targets, a list of scene changes | Record (button or key R), switch the map |
| Room | The room model in 3D: floor image, reflectors, walked cells | Start or stop the room-scan profile, reset the model |
| Recordings | Every recording with its note | Start, stop, summary, replay, download, delete |
| System | Stream state, version, the running profile, the classifier rules, known limits | Switch the radar profile |

## What it can and cannot do

Measured on 2026-12-14, one room, one person:

| Question | Result |
|---|---|
| A person who walks | Detected by the demo in 81 % of frames (100 ms frames, firmware clutter removal on). Not measured in the service's own profile. |
| A person who sits or stands still | Detected as a still target: 100 % of classified frames (seated, 2.3 m, 103 s) and 95 % (standing, 2.2 m, 75 s). |
| Breathing | Not detected. The chest cell moves 4 to 5.5 mm, but no repeating pattern rises above the noise. |
| The static room | 28 stable 10 cm cells in 30 s at CFAR 6 dB (2 at the default 15 dB). Sharp in distance (4.4 cm), coarse in direction (15° by 58°). |

Not measured: an empty room in the presence profile (so the false-alarm rate of "still presence" is
unknown), more than one person, any distance beyond 5 m. The left/right and up/down signs of the axes are
not verified, and the angles are not calibrated.

## Safety of the radar firmware

- Do not set a frame period under 33 ms. A 20 ms period halted the firmware, and only the reset switch (S2)
  recovered it. radarscope refuses such a profile.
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
src/radarscope/            package: reader, sources, protocol, profile, pipeline, room, analysis,
                           recorder, engine, server, config, cli
src/radarscope/profiles/   radar profiles (presence_5hz, room_scan)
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
