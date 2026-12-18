# Operations

## Hardware setup

- TI IWR6843LEVM with the mmWave SDK 03.05 out-of-box demo, as delivered. Switch S1 in functional mode.
- One USB cable to the host. The board appears as a Silicon Labs CP2105 with two serial ports. Linux needs
  no driver install (`cp210x` is in the kernel).
- **Mount:** upright, antenna end up, the row of four receiver patches horizontal, component side toward
  the room. With another orientation the demo detects little and reports wrong angles.
- Keep 20 cm between people and the board while it runs (user guide, EN 62311 note).

Find the ports:

```bash
ls -l /dev/serial/by-id/
```

The CLI port ends in `-if00-port0` and the data port in `-if01-port0`. The user that runs the service must
be in group `dialout`.

## Three ways to run

| Way | Use it when | Start |
|---|---|---|
| systemd unit through Ansible | The permanent service on a radar host | `ansible-playbook playbooks/radarscope.yml` in monad-knowledge `infra/ansible` |
| Container | A host with Docker and nothing else | `docker compose up -d` with a `.env` file (see `compose.yaml`) |
| From a workstation over SSH | Development. The radar host needs only Python and pyserial. | `uv run radarscope serve --ssh monad@<host>` |

Without a radar, `uv run radarscope serve --demo <directory of recordings>` loops the newest recording of
each profile as if it were the sensor. Use it for demos and for work on the app. It keeps its own room model.

Only one of them can run for one radar. The reader opens the ports exclusively, so a second one fails with
a clear error in the log.

## Configuration

One TOML file, every key optional. `src/radarscope/config.py` lists all keys.

| Key | Default | Meaning |
|---|---|---|
| `[source] ssh_host` | empty | Read the radar through SSH on that host |
| `[source] cli_port`, `data_port` | `/dev/ttyUSB0`, `/dev/ttyUSB1` | Use the `/dev/serial/by-id/` names on a real host |
| `[source] replay` | empty | Start with a recording |
| `[profile] path` | empty | A custom profile. It becomes the start profile. |
| `[server] host`, `port` | `127.0.0.1`, `8765` | |
| `[server] token` | empty | Guards every change. The variable `RADARSCOPE_TOKEN` wins over the file. |
| `[recording] dir` | `recordings` | |
| `[archive] enabled` | `false` | Keep every frame of the live sensor (see "Continuous archive") |
| `[archive] dir` | `<recording dir>/continuous` | |
| `[archive] segment_minutes` | `60` | A file ends at each such boundary of the UTC clock |
| `[archive] max_days`, `max_gb`, `min_free_gb` | `30`, `120`, `20` | The three retention limits |
| `[classifier] <field>` | see `pipeline.Settings` | Any threshold |

## Security

- Viewing is always open. Do not expose the port to the Internet.
- Without a token, every client can record, replay, switch the profile and delete recordings.
  Set a token on any network you do not fully control.
- The token travels in a header over plain HTTP. On an untrusted network, put a TLS proxy in front.

## Daily work

| Task | How |
|---|---|
| See the state | App, System view. Or `curl http://<host>:8765/api/status` |
| Logs | `journalctl -u radarscope -f`, or `docker compose logs -f` |
| Stop the radar for another tool | `sudo systemctl stop radarscope`, later `start` |
| Record without the app | `radarscope record --label <l> --seconds <n>` (stop the service first) |
| Read a recording offline | `radarscope analyze <file>.bin` |
| Monitor | Scrape `/metrics`. Alert on `radarscope_up == 0` for some minutes. |

Recordings stay on the host. Nothing uploads them. A 5 frames/s recording needs about 44 kB per second.

The service keeps its state in `<recording dir>/_state`: one `room-<profile>.npz` per profile (saved every
60 s and at shutdown) and `annotations.json` (the names given to places). To start the room model again,
use "Reset model" in the app. To move a radar to another room, reset both profiles and remove the names.

## Continuous archive

Without the archive, the service keeps a frame only while a recording runs. With `[archive] enabled = true`,
it writes every frame of the live sensor to `<recording dir>/continuous`, one file per `segment_minutes`.
A file has the format of a recording and the same note file, so Summary, Replay, Download and Delete work
on it (Recordings view, "Continuous archive", or the `/api/recordings/{name}` calls with the file name).

- A file also ends when the radar configuration changes and when the stream stops. A replay and a demo are
  not archived.
- The note file is written when the file opens and again when it closes. After a kill, the last file has a
  note without `stopped_unix` and without counts, and at most the last 5 s of frames are missing.
- When a file opens, and at service start, the service removes the oldest closed files while one limit is
  broken: a file older than `max_days`, the archive larger than `max_gb`, the disk below `min_free_gb` free.
  It removes only `*.bin` files of the archive folder and their note files. Recordings are never removed.
- On a disk that is below `min_free_gb` for another reason, the archive keeps only the file it writes.
- A write error (full disk, missing folder) does not stop the live stream. The service logs it, shows it in
  the System view and in `GET /api/archive`, and tries again at the next file.
- Monitor `radarscope_archive_writing` (1 while a file is open) and `radarscope_archive_removed_total`.

Size: one recording of `presence_8hz` on 2026-12-14 held 4.1 MB for about 98 s, which is roughly 3.6 GB
per day. This is an estimate from one file. A Summary of a full one-hour file runs the whole classifier
over it and takes much longer than a Summary of a short recording (not measured).

## Room plan

The Live view shows the room from a room plan: a scan file whose objects have names (`Wall_0`,
`Floor_Kitchen`, `sofa_rect_0`). A RoomPlan export has them, for example the GLB or OBJ file of a
Polycam room-plan scan.

```bash
uv sync --extra scan                                   # trimesh and pillow, needed only for this command
uv run radarscope scan plan.glb --config <config> --pose 1.27 1.85 0.78 -138
```

The command keeps each named object as one part and writes `<recording dir>/_state/scene.npz` and
`scene-pose.json`. It sets the edits of an older plan aside (`scene-edits.old.json`). Restart the service
to load a new plan. The radar host does not need trimesh: convert on another machine and copy the two
files into `_state`.

`--pose` is the radar in the plan's frame: x, y, height above the plan's floor (metres, Z up) and the turn
of the boresight from the plan's +Y axis toward +X (degrees). The command finds the up axis from the
floors, so a Y-up file is turned: a point (x, y, z) of the file is at (x, −z, y).

Set the pose in the app: Live, Edit. Drag the radar on the plan, drag its white handle to turn it, then
Save pose. A right-click on the floor has "The radar is here" and "The radar looks at this point".
"Does the pose fit the radar data" shows where the walked cells fall at the pose on the screen. A body
walks on free floor, so a higher share on free floor is a better fit. Height and the left-right sign
do not change that number much: set them from what you know.

To correct the plan, right-click a piece of furniture: rename, change its class, turn, hide. In Edit,
drag a piece to move it. The edits are in `_state/scene-edits.json` and the stored scan is not changed.

A file without room-plan names (a photographic mesh) is still stored, thinned to 5 cm cells (`--cell`),
but the Live view does not draw it.

Measured on 2026-12-14 with a photographic scan: an automatic pose search on 40 steady reflectors was not
decisive (best pose 80 %, 99th percentile of all poses 67.5 %). Measured on 2026-12-16 with a room plan
and 37 hours of radar time (720 walked cells): with the radar fixed below the television, the best turn
put 89.6 % of the walked cells on free floor, a turn straight at the opposite wall 76.5 %, and the best
turn with left and right swapped 88.3 %. The left-right sign is therefore not decided by this number.

## Activity journal

The service writes one JSON line per event to `<recording dir>/_state/events/YYYY-MM-DD.jsonl` (UTC day):
walks with their line on the floor, stays with their place and length (`docs/api.md`). The files grow by
a few hundred bytes per event and nothing removes them. A replay writes nothing. A write error is logged,
counted in `GET /api/activity` (`write_errors`), and does not stop the radar loop.

## Database (PostgreSQL with MobilityDB)

The service can push the activity journal into a database, so that walks and stays can be queried
with SQL beside a floor plan. A walk becomes a `tgeompoint`, a stay a point with a time span.

1. The owner of the database creates the tables. `radarscope db-schema` prints the SQL
   (`src/radarscope/sql/radar_schema.sql`). It needs PostGIS, MobilityDB and SRID 900010.
2. Give the service a role that can only add rows:
   `GRANT USAGE ON SCHEMA trajectory TO radarscope; GRANT SELECT, INSERT ON trajectory.radar_event,
   trajectory.radar_path, trajectory.radar_stay TO radarscope;`
3. Install the driver: `uv sync --extra postgres`.
4. Configure it:

```toml
[database]
url = "postgresql://radarscope:<password>@<host>:5432/<database>"   # or RADARSCOPE_DATABASE_URL, which wins
floor = "radar-living-room-1"   # the floor of the database whose frame the room plan is in
source = ""                     # this radar's name in the tables; empty: /radarscope/<hostname>
```

The journal on disk stays the record. The sink asks the database for the highest entry number it
holds for this source, reads the journal after it, and inserts. So the first push, a push after an
outage and a push of a new event are the same path, and a database that was away for a week gets the
whole week. Every insert is `ON CONFLICT DO NOTHING`: a repeated push changes nothing. The radar loop
never waits for the database.

| What you see in `GET /api/activity` -> `database` | Meaning |
|---|---|
| `connected: true`, `lag_events: 0` | The database holds every journal entry |
| `connected: false`, `last_error` set | No connection now. The sink tries again, first after 10 s, then with a longer pause up to 5 min |
| `rejected` above 0 | The database refused the typed row of an entry (the reason is in the service log). The entry is in `radar_event` with `rejected = true` |
| `halted` set | The database holds a higher entry number than the journal: the journal directory was reset. Set a new `source` name and restart |

Coordinates: the plan is in metres, the tables in centimetres (SRID 900010), the same frame. A floor with
the plan's rooms as cells must be in that frame too, or a spatial join with a room is wrong.

Metrics: `radarscope_database_connected`, `radarscope_database_lag_events`, `radarscope_database_errors_total`.

Test against a real database: set `RADARSCOPE_TEST_DATABASE_URL` to a DISPOSABLE PostGIS + MobilityDB
(the test drops and creates the three tables) and run `uv run --extra postgres pytest tests/test_pgsink.py`.

## Pan rotor

A rotor turns the radar so one board can look at several sectors. The hardware, the firmware (`rotor-fw`,
ESP32-C5) and the build manual are in monad-knowledge `infra/hardware/radar-mount/` and
`publications/isk-rotor-guide/`. **Nothing of it has run together yet**: the service was tested against an
in-memory copy of the firmware's protocol (`FakeLink`).

1. Flash `rotor-fw` 0.2 or later (an older firmware does not echo request ids, and the service needs them).
2. On the radar host, find the board: `ls /dev/serial/by-id/`. Use that path, never `/dev/ttyACM0`. The
   service user needs the `dialout` group, as for the radar.
3. Configure it, start in manual mode:

```toml
[rotor]
enabled = true
port = "/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_<MAC>-if00"
sign = 1          # +1: a + angle turns the radar counter-clockwise seen from above
mode = "manual"
```

4. Commission it, with the token in `X-Radarscope-Token`:
   - `POST /api/v1/rotor/home`, then follow `GET /api/v1/events?types=rotor` until `done`.
   - `POST /api/v1/rotor/goto {"deg": 30}`. Watch the platter. If it turned clockwise seen from above, set
     `sign = -1` and restart.
   - Measure the steps per turn on the firmware (its README) before you trust angles to a degree.
5. Set a schedule, either in the config file (the start schedule) or with `PUT /api/v1/rotor/schedule`
   (kept in `<recording dir>/_state/rotor.json`, wins over the file until `DELETE /api/v1/rotor/schedule`):

```json
{"mode": "sectors", "sectors": [-60, 0, 60], "dwell_s": 60, "cycle_every_s": 900, "rest_deg": 0}
```

That rests at 0 deg and makes one tour of three sectors every 15 min. `cycle_every_s = 0` tours without a
rest. `dwell_s` must be at least the pipeline's warm-up (`min_window_s`, 12 s): each arrival starts a new
window, and a dwell shorter than the warm-up never gives a still-target decision.

What the rotor changes in the rest of the service:

| Part | With a rotor |
|---|---|
| Live frames, `labels`, `frame` events | Carry `rotor` (`deg`, `turn_deg`, `moving`, `settled`, `home`, `dwell_id`) |
| Pipeline window | Starts again at every settled arrival: tracks and still targets restart |
| Room model | Only settled frames at 0 deg (the stored pose) |
| Activity journal and database | Only settled frames at 0 deg, once the new window is ready. The meanings stay those of a fixed radar: a gap is a gap, whatever its cause |
| Recordings and archive | The sidecar has a `rotor` list: each change of angle or motion with its time |
| A replay | Carries no rotor pose. The tour pauses while a replay plays |
| A dead or unhomed rotor board | No frame is "settled at 0 deg", so the room model and the journal get nothing until it is back. Watch `radarscope_rotor_connected` and `radarscope_rotor_homed` |
| A return to 0 deg | Walks open when the radar turned away end at their last seen point; stays end when the time away is longer than 20 s; time away does not count toward `vacant` |

The rotor keeps its link open and tries again every 5 s. A board reset (`boot`) clears `homed`; the tour
homes again by itself. Metrics: `radarscope_rotor_connected`, `_homed`, `_moving`, `_deg`,
`_moves_total`, `_homes_total`, `_errors_total`, `_connects_total`.

## Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| The firmware does not answer after a configuration change | One frame did not fit its period (chirps + processing + UART), so the demo halted. Two cases on 2026-12-14 | Press S2. A USB port power cycle from the host did not recover it. radarscope refuses such a configuration from every entry point, so this needs a bypass of the service. |
| The Live view says that no room plan is stored | The stored scan has no named parts, or there is none | Store a room plan (above). The Signals view works without it. |

| Symptom | Cause | Action |
|---|---|---|
| Banner "The radar stream stopped: reader exited with code 2", log shows `CLI ERR ... no reply` | The demo does not answer on the CLI port: wrong port, board in flashing mode, or the firmware halted | Check the ports. Press the reset switch S2 on the board. The service retries every 5 s. |
| The reader exits at once with a lock error on the port (exact text not recorded) | Another process holds the radar | Stop the other process |
| The reader exits at once with a permission error on the port (exact text not recorded) | The user is not in `dialout` | `sudo usermod -aG dialout <user>`, then log in again |
| `lost` rises in the top bar | The host reads the UART too slowly, or the frame does not fit the period | Check the host load, and the time left per frame in the System view. |
| The scene stays "Empty" with a person in view | The mount is wrong, or the person is closer than 0.5 m or farther than 5 m | Check the mount. Look at the 3D scene for points. |
| "Still presence" in an empty room | Unknown false-alarm rate: an empty room was never measured in this profile | Record 60 s of the empty room and raise `micro_db` above its level |
| The radar keeps running after the service died | The process was killed with SIGKILL, so `sensorStop` was not sent | Start the service again. Every start sends `sensorStop` first. |
| Container: `/healthz` is 503 | The devices are not mapped, or the host gid of the ports is not 20 | Check `devices:` in `compose.yaml` and `ls -ln /dev/ttyUSB*` |

## Release

1. Set the version in `src/radarscope/__init__.py`.
2. Move the `[Unreleased]` entries of `CHANGELOG.md` under a new `## [<version>] - <date>` heading.
3. Commit, then tag `v<version>` and push the tag.

CI refuses a tag that does not match the version, and a version without a changelog section. It publishes
the image to `ghcr.io/monad-wireless/radarscope` and attaches the wheel and the sdist to a GitHub release.
