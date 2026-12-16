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

## Room scan

A 3D scan of the room (GLB, OBJ or PLY, for example from a phone's LiDAR scanner) can be the background
of both 3D views.

```bash
uv sync --extra scan                                   # trimesh and pillow, needed only for this command
uv run radarscope scan room.glb --config <config> --pose 1.45 -1.3 0.05 0
```

The command merges the vertices of each 5 cm cube (`--cell`), keeps their mean colour, and writes
`<recording dir>/_state/scene.npz` and `scene-pose.json`. Restart the service to load a new scan. The radar
host does not need trimesh: convert on another machine and copy the two files into `_state`.

`--pose` is the radar in the scan's frame: x, y, height (metres, Z up) and the turn of the boresight from
the scan's +Y axis toward +X (degrees). A glTF file is Y up, and the command turns it: a glTF point
(x, y, z) is at (x, −z, y). Set the pose later in the app (Room view, "Radar in the scan"): the picture
moves as you type, and "Save pose" stores it. A good pose puts the steady reflectors on walls and
furniture. Distance is the sharp quantity.

The service draws whatever `scene.npz` holds: `vertices`, `faces`, `colors`, `normals` and a JSON `meta`.
A modelled room (walls and furniture with one flat colour per piece) sets `"shaded": true` in `meta`, and
the app then lights it. To go back to the scan, put the scan's file back under the name `scene.npz` and
restart.

In the Room view, a click on the room keeps that point: its coordinates from the radar and in the scan,
with "Copy", "Name it" and "The radar is here" (which moves the pose there). The tracks map of the Live
view shows the position under the mouse, and a click copies it.

Measured on 2026-12-14 with one living-room scan (160,554 vertices, 41,683 after the merge): an automatic
pose search over 51,714 poses was not decisive. The best pose explained 80 % of 40 steady reflectors, the
99th percentile of all poses 67.5 %, and poses with and without swapped left and right scored within one
reflector. The pose is therefore set by hand.

## Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| The firmware does not answer after a configuration change | One frame did not fit its period (chirps + processing + UART), so the demo halted. Two cases on 2026-12-14 | Press S2. A USB port power cycle from the host did not recover it. radarscope refuses such a configuration from every entry point, so this needs a bypass of the service. |
| The 3D scene of the Live view moves in steps | With a room scan, the 3D scene draws at most 4 times per second | Switch "Scan" off in the Live view. The tracks map and the speed picture are not affected. |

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
