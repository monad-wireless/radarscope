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

## Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| Banner "The radar stream stopped: reader exited with code 2", log shows `CLI ERR ... no reply` | The demo does not answer on the CLI port: wrong port, board in flashing mode, or the firmware halted | Check the ports. Press the reset switch S2 on the board. The service retries every 5 s. |
| The reader exits at once with a lock error on the port (exact text not recorded) | Another process holds the radar | Stop the other process |
| The reader exits at once with a permission error on the port (exact text not recorded) | The user is not in `dialout` | `sudo usermod -aG dialout <user>`, then log in again |
| The firmware does not answer after a profile change | A frame period under 33 ms halts it (20 ms did on 2026-12-14) | Press S2. radarscope refuses such a profile, so this needs a hand-edited one. |
| `lost` rises in the top bar | The host reads the UART too slowly, or the frame does not fit the period | Check the host load. A heatmap frame needs about 94 ms of the 200 ms period. |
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
