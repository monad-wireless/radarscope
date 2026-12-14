# Changelog

All notable changes to radarscope. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html). The version has one
source, `src/radarscope/__init__.py`. A release is a `v<version>` tag whose section exists here: CI refuses
the tag otherwise.

## [Unreleased]

## [0.1.0] - 2026-12-14

First version. Built in one evening against one IWR6843LEVM in one living room. Every threshold is
provisional (see `docs/signal-processing.md`).

### Added

- **Reader** (`reader.py`): sends a profile to the out-of-box demo CLI and streams framed packets. Standard
  library plus pyserial. Opens both serial ports exclusively and sends `sensorStop` when it stops.
- **Sources**: the sensor on local serial ports, the sensor over SSH (the reader is piped to
  `python3 -`, so the radar host needs no install), and a replay of a recording.
- **Profiles**: `presence_5hz` (200 ms frames, complex azimuth heatmap, firmware clutter removal off) and
  `room_scan` (the same with CFAR 6 dB and a second azimuth peak from 20 %). A profile with a frame period
  under 33 ms, or one that needs more than 80 % of the period on the UART, is refused.
- **Pipeline**: removal of Doppler-leakage points, an activity map and a breathing-band map from the
  azimuth heatmap, and a rule classifier: `moving`, `still_breathing`, `still_presence`, `empty`, `scan`.
- **Room model**: a Capon range-azimuth image of the frame-averaged heatmap, stable static reflectors and
  the cells a moving body occupied.
- **Recorder**: raw records with a JSON sidecar. Offline analysis (`radarscope analyze`) and replay through
  the same pipeline.
- **Service**: FastAPI with REST endpoints, one WebSocket message per frame, `/healthz` and Prometheus
  `/metrics`. An optional access token (`[server] token` or `RADARSCOPE_TOKEN`) guards every change.
- **App**: a single-page app with no build step. Views: Live, Room, Recordings, System. Light and dark
  theme, phone layout, plotly vendored.
- **Packaging**: container image and `compose.yaml`, CI (lint, tests on Python 3.12 to 3.14, image smoke
  test, GHCR publish, tagged release).
- **License**: GPL-2.0-only.

### Known limits

- Breathing of a seated person at 2.3 m was not detected (103 s recording).
- Not measured: an empty room in the presence profile, a walk in the presence profile, more than one
  person. The false-alarm rate of `still_presence` is unknown.
- The left/right and up/down signs of the axes are not verified, and the angles are not calibrated.

[Unreleased]: https://github.com/monad-wireless/radarscope/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/monad-wireless/radarscope/releases/tag/v0.1.0
