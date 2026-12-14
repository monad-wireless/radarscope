"""Sensor reader. Runs beside the radar: configures the demo and streams framed packets.

This file is self-contained (standard library plus pyserial) because radarscope pipes it
to ``python3 -`` on the radar host over SSH. Nothing is installed or written on that host.

    python3 -u reader.py <cfg_base64> <cli_port> <data_port>

stdout: records ``<f8 host_unix_time><u4 nbytes>`` + raw packet, flushed per packet.
stderr: one line per CLI command and a final summary.
The reader opens both ports exclusively, so a second reader fails at once. It sends
``sensorStop`` when stdout closes or on SIGTERM / SIGHUP.
"""

import base64
import os
import signal
import struct
import sys
import time

import serial

MAGIC = bytes([2, 1, 4, 3, 6, 5, 8, 7])


def main() -> int:
    cfg = base64.b64decode(sys.argv[1]).decode().splitlines()
    log = sys.stderr
    out = sys.stdout.buffer
    cli = serial.Serial(sys.argv[2], 115200, timeout=0.05, exclusive=True)
    dat = serial.Serial(sys.argv[3], 921600, timeout=0.2, exclusive=True)

    def cmd(line: str, wait: float = 3.0) -> bool:
        cli.reset_input_buffer()
        cli.write((line + "\n").encode())
        buf = b""
        t0 = time.time()
        while time.time() - t0 < wait:
            buf += cli.read(512)
            if b"Done" in buf or b"Error" in buf or b"not recognized" in buf:
                break
        ok = b"Done" in buf
        if not ok:
            tail = buf.decode("latin-1", "replace").replace("\r", "").strip().splitlines()[-2:]
            log.write(f"CLI ERR {line} :: {tail or 'no reply'}\n")
            log.flush()
        return ok

    def stop(*_: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)

    n = 0
    code = 0
    try:
        cmd("sensorStop")
        for line in cfg:
            line = line.strip()
            if not line or line.startswith("%") or line == "sensorStop":
                continue
            if not cmd(line, 5.0 if line.startswith("sensorStart") else 3.0):
                log.write("ABORT: the demo did not accept the line above\n")
                return 2
        log.write("CLI OK: sensor started\n")
        log.flush()
        dat.reset_input_buffer()
        buf = bytearray()
        while True:
            chunk = dat.read(max(1, dat.in_waiting))
            if not chunk:
                continue
            buf += chunk
            while True:
                i = buf.find(MAGIC)
                if i < 0:
                    del buf[:-7]
                    break
                if i > 0:
                    del buf[:i]
                if len(buf) < 40:
                    break
                total = struct.unpack_from("<I", buf, 12)[0]
                if total > 200000 or total < 40:
                    del buf[:8]
                    continue
                if len(buf) < total:
                    break
                pkt = bytes(buf[:total])
                del buf[:total]
                out.write(struct.pack("<dI", time.time(), total) + pkt)
                out.flush()
                n += 1
    except BrokenPipeError:
        pass
    except SystemExit as e:
        code = int(e.code or 0)
    finally:
        ok = cmd("sensorStop")
        try:
            log.write(f"STOP frames={n} stop_ok={ok}\n")
            log.flush()
        except OSError:
            pass
        os._exit(code)


if __name__ == "__main__":
    main()
