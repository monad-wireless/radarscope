# Changelog

All notable changes to radarscope. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html). The version has one
source, `src/radarscope/__init__.py`. A release is a `v<version>` tag whose section exists here: CI refuses
the tag otherwise.

## [Unreleased]

### Added

- **Pan rotor** (`rotor.py`, `[rotor]` in the config, off by default). An ESP32-C5 under the radar turns it
  (firmware `rotor-fw` 0.2 in monad-knowledge `infra/hardware/radar-mount/`). `GET /api/v1/rotor`,
  `PUT`/`DELETE /api/v1/rotor/schedule` (ETag, If-Match), `POST /api/v1/rotor/{home,goto,stop}`. A schedule is
  `manual` or `sectors`: tours of the sectors with a dwell at each, back to back or one tour every
  `cycle_every_s` with a rest between, optional hold while a body is tracked, homing every N tours. Live frames
  and `labels` carry the rotor's pose (`rotor`). Each settled arrival starts a new pipeline window. The room
  model and the activity journal take only settled frames at 0 deg (the stored pose), and the journal only once
  the new window is ready. On a return to 0 deg the journal first closes what the time away ended
  (`Activity.suspend`): walks end at their last seen point, stays end when the gap passed 20 s, and unwatched
  time does not count toward `vacant`. Recording and archive sidecars get a `rotor` list of angle changes; the
  archive rewrites its sidecar at each change, so a crash keeps them. Event type
  `rotor` (opt-in), metrics `radarscope_rotor_*`. The Live view turns the live layers by the rotor's angle.
  Tested against an in-memory copy of the firmware's protocol only: no rotor has run with it.

- **A machine is not a person.** A still target whose cycles are even (lengths within 3 %, heights within 6 %,
  at least 5 cycles in 60 s) is marked `regular`: shown as a faint mark, not counted in `people`, not a stay,
  not a parked place, and a person behind it is no longer its echo. Still targets also carry `move_mm`,
  `cycle_cv` and `cycle_amp_cv`. Settings `regular_cv` (0 = off), `regular_amp_cv`, `regular_min_cycles`,
  `regular_window_s`, `regular_release`, `regular_hold_s`. Measured by replay of 7 archive segments of
  2026-12-16 (7,739 updates): an object at 1.98 m that switches every 3.97 s is marked in 965 of its 1,664
  updates, other still targets in 101 of 14,352. One object, one person, limits chosen on them.
- **A repeat rate from the angle.** When the complex signal of a still target shows no period, the rate comes
  from the cell's angle around its fitted circle (`displacement_mm`, `first_period_rate`). The first
  autocorrelation maximum is used, so a rate of 21 is not reported as 10.5 or 7.

- **Room plan.** `radarscope scan` keeps a scan file with room-plan names (`Wall_0`, `Floor_Kitchen`,
  `sofa_rect_0`) as named parts: rooms with their floor area, furniture, doorways and windows. Nothing is
  merged or thinned. `GET /api/scene/plan`, `GET /api/scene/fusion` (the radar's reflectors, walked cells and
  stay cells on the plan at the stored pose, with the score a random pose gets).
- **Edits of the plan.** `PUT` and `DELETE /api/scene/parts/{name}`: move, turn, rename, re-class or hide a
  piece of furniture. The stored scan is not changed.
- **Activity journal** (`activity.py`, `journal.py`): events `occupied`, `vacant`, `room`, `path`,
  `stay_start`, `stay_end` from the live frames, with place names from the room plan. One JSON line per
  event in `_state/events/`. `GET /api/activity`, `GET /api/activity/summary`, CloudEvents type `activity`.
- **Live view** (`twin.js`, three.js 0.160.1 vendored): the room in 3D and as a floor plan with points,
  bodies, still targets, journal walks, stay cells, the radar image and reflectors. A right-click on a
  piece, the floor or the radar opens its tools. Edit mode: drag the radar, its turn handle or a piece.

- **Database sink** (`pgsink.py`, config `[database]`, extra `postgres`): pushes the activity journal into
  PostgreSQL with MobilityDB. A walk is a `tgeompoint` in `trajectory.radar_path`, a stay a point and a
  `tstzspan` in `trajectory.radar_stay`, every entry a row of `trajectory.radar_event`. It follows the
  journal from the highest entry the database holds, so an outage loses nothing. `radarscope db-schema`
  prints the tables. See `docs/operations.md`.
- **Echo rule for still targets** (`Settings.still_echo_deg`, 35 degrees). A still target behind a nearer one
  in the same direction is a second return of that body: it is shown, marked `echo`, and not counted as a
  person, a parked place or a stay. Measured on 2026-12-16 with one person for 15 minutes: the people
  estimate was 3 in 99 % of 891 updates before, and 1 in 100 % with the rule. The angle was chosen on that
  one recording. Two still people in one direction now count as one.

### Changed

- The app has the views Live, Signals, Recordings, Service and System. The Room view and the plotly 3D
  scene are removed. The plots of the radar's own frame are in Signals and are made when it is opened.
- The default event types of `/api/v1/events` and `/api/v1/ws` now include `activity`.
- A room plan in the 3D views replaces the photographic scan: `scan.trace` and the pick tools are gone.

- **Continuous archive** (`archive.py`, config section `[archive]`, off by default). The service writes every
  frame of the live sensor to `<recording dir>/continuous`, one replayable file per hour, and removes the
  oldest files by age, total size and free disk space. `GET /api/archive`, a list in the Recordings view,
  metrics `radarscope_archive_writing` and `radarscope_archive_removed_total`. See `docs/operations.md`.
- **Service API v1** ("radar as a service"). `PUT /api/v1/config` takes a packaged profile, a request in
  physical terms (`spec`: reach, range step, fastest speed, speed step, frame rate, outputs) or raw radar
  commands. `POST /api/v1/config/validate` checks one without touching the radar. `GET /api/v1/events`
  (Server-Sent Events, resumes with `Last-Event-ID`) and `WS /api/v1/ws` send CloudEvents 1.0 with a
  sequence number: `config`, `labels` (once per second), `frame`, `status`. `GET /api/v1/capabilities`,
  `/api/v1/labels`, `/api/v1/stats`, and an AsyncAPI 3.0 document at `/api/v1/asyncapi.json`. Errors are
  RFC 9457 problem details. See `docs/api.md`.
- **Designer** (`designer.py`): turns a request into radar commands and says what it rounded.
- **Profiles** `presence_8hz` (the new default: 0.126 m/s speed bins in place of 0.81, 8 frames/s, 5.6 m),
  `doppler_3hz` (the radar's range-Doppler map) and `low_latency` (points only, 18 frames/s).
- **Tracker** (`tracker.py`): moving points are grouped and followed with one Kalman filter per body.
  Tracks have an id, a velocity and a 30 s path. A weak track behind a stronger one in the same direction
  is marked as a shadow. A place where a track ended, or where a still target was when a motion started,
  stays as a parked place.
- **People estimate**: tracks + still targets + parked places. Not validated against a head count.
- **Speed over time**: per frame, the summed signal of the moving points per speed bin.
- **Radar statistics**: processing time, UART time, time left per frame and temperature, from the demo's
  statistics output, in every frame message.
- **Room scan.** `radarscope scan <file>` stores a 3D scan of the room (GLB, OBJ, PLY; optional extra
  `scan`). Both 3D views draw it with its colours, in the radar's frame, cut open on the radar's side.
  `GET /api/scene`, `GET /api/scene/mesh`, `PUT /api/scene/pose`. The Room view has pose controls that
  move the picture as you type. With a scan, the Live 3D scene draws at most 4 times per second and never
  holds back the canvas panels.
- **App.** A Service view (designer with a frame-time budget bar, apply, a live view of the event stream,
  code to copy). In the Live view: a tracks map and a speed-over-time picture, both drawn on a canvas, a
  people estimate, and the age of the picture with its parts.

### Changed

- **A profile is checked against the whole frame, not only the UART.** Chirps + radar processing + UART
  output must stay under 90 % of the period, with room for 150 points. Two profiles that passed the old
  check halted the board. The radar cube size, the band and the loop count are checked too.
- The still-target stage runs in a worker thread on a live stream. It took 23 to 53 ms once per second on
  the frame path.
- A recording replays with the profile it was made with, also when it is the start recording.
- A point counts as moving from 1.5 speed bins (0.19 m/s in the fine profiles), at most from 0.4 m/s.

- **Tracks.** A moving person now has a smoothed path of the last 30 s, a body extent (height span and
  width from the moving points) and one track that restarts after a jump of more than 1.2 m.
- **Dwell.** A still target reports how long its place has held a still target without a break.
- **Range over time.** Each map update carries the strongest direction per range bin. The app draws the
  last 3 minutes as a picture: a walker is a slanted line, a still person a level line.
- **Room model on disk.** One file per profile in `<recording dir>/_state`, saved every 60 s and at
  shutdown, continued at start. A model made with another geometry is ignored, not misread.
- **Room model layers.** The ceiling candidate (the strongest steady return that points at least 45° up),
  the places where still targets stay, and for each reflector its mean angles and their spread.
- **Named places.** `POST /api/room/annotations` and `DELETE /api/room/annotations/{id}`. A reset of the
  room model keeps the names.
- **Demo mode.** `radarscope serve --demo DIR` loops the newest recording of each profile as if it were the
  sensor. It keeps its own room model in `_state_demo`.
- **App.** One 3D scene with the room under the live people, camera presets (3D, top, from the radar,
  side), dot colour by state, height, speed or signal, layer switches in the Room view, resolution cells,
  click a reflector to name it, a confirmation before a room reset.

### Changed

- The slow-motion trace and the text of the Live view now follow the still target whose motion repeats
  best, not the strongest one. In a 6 minute recording the repeating motion was never at the strongest
  target.
- A place that reports a rate keeps it down to a score of 0.55 (`acf_release`), so the scene label does
  not flip at the 0.7 threshold.
- The top view shows the change map while somebody walks, because no still-people map exists then.

### Measured (2026-12-14, the same room)

- A longer room scan does not add reflectors: 54 after 30 s, 50 after 258 s. All 26 steady reflectors
  appeared again in an independent capture within 0.15 m (median 2.2 cm).
- Ceiling candidate: 1.986 m above the radar in both captures. Not checked with a tape measure.
- A motion that repeats 21.0 to 22.6 times per minute showed at 3.2 to 3.5 m, about 1 m behind the
  strongest still target, in 61 % of that target's updates over 6 minutes. It fits the breathing of a
  person who leans back. It is not confirmed.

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
