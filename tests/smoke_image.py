"""Smoke test of the container image: it must serve the app and classify a replayed recording.

    uv run python tests/smoke_image.py --image radarscope:test

No radar is needed. The script writes a synthetic recording (a static room with one
breathing reflector), starts the image with ``serve --replay``, and checks the HTTP
surface while the replay runs. It is not collected by pytest (the name has no test_ prefix).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from conftest import make_packet, scene  # noqa: E402

from radarscope import __version__  # noqa: E402
from radarscope.profile import load_profile  # noqa: E402
from radarscope.recorder import Recorder  # noqa: E402

PORT = 18765


def get(path: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}", timeout=3) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except OSError:
        return 0, b""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", required=True)
    args = ap.parse_args()

    profile = load_profile(None)
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        d.chmod(0o755)
        rec = Recorder(d)
        path = rec.start("smoke", "synthetic", "presence_5hz", profile.text, "smoke")
        for i, z in enumerate(scene(profile, 150, 0.25, np.random.default_rng(0))):
            rec.write(1.7e9 + i * 0.2, make_packet(i, None, z), "empty", 0, None)
        rec.stop()
        for f in d.iterdir():
            f.chmod(0o644)

        name = "radarscope-smoke"
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        subprocess.run(
            ["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{PORT}:8765", "-v", f"{d}:/fixture:ro",
             "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL", args.image,
             "serve", "--replay", f"/fixture/{path.name}", "--host", "0.0.0.0"],
            check=True, capture_output=True,
        )
        try:
            deadline = time.time() + 40
            scenes: set[str] = set()
            up = False
            while time.time() < deadline:
                code, body = get("/api/status")
                if code == 200:
                    st = json.loads(body)
                    up = up or (st["up"] and st["mode"] == "replay")
                    if st.get("ready") and st.get("scene"):
                        scenes.add(st["scene"])
                    if "still_breathing" in scenes:
                        break
                time.sleep(1)
            checks = {
                "the replay ran": up,
                "the classifier reported still_breathing": "still_breathing" in scenes,
                "GET / serves the app": get("/")[0] == 200 and b"radarscope" in get("/")[1],
                "GET /static/app.js": get("/static/app.js")[0] == 200,
                "GET /static/vendor/plotly.min.js": get("/static/vendor/plotly.min.js")[0] == 200,
                "the version matches the source": json.loads(get("/api/system")[1]).get("version") == __version__,
                "GET /metrics": b"radarscope_frames_total" in get("/metrics")[1],
            }
            user = subprocess.run(["docker", "exec", name, "id", "-u"], capture_output=True, text=True).stdout.strip()
            checks["the process is not root"] = user == "1000"
            stop = subprocess.run(["docker", "stop", "-t", "20", name], capture_output=True)
            code = subprocess.run(["docker", "inspect", "-f", "{{.State.ExitCode}}", name], capture_output=True, text=True).stdout.strip()
            checks["SIGTERM stops it cleanly (exit 0)"] = stop.returncode == 0 and code == "0"
        finally:
            logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    for k, ok in checks.items():
        print(("PASS  " if ok else "FAIL  ") + k)
    if not all(checks.values()):
        print(logs.stdout[-3000:], logs.stderr[-3000:], sep="\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
