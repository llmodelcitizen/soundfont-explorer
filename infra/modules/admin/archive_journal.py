"""Ship the boot journal to S3. Installed by cloud-init before the admin bundle runs."""
import gzip
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time
import uuid

CURSOR = Path("/run/sfadmin-journal.cursor")
FIELDS = "__CURSOR,__REALTIME_TIMESTAMP,_BOOT_ID,_SYSTEMD_UNIT,SYSLOG_IDENTIFIER,PRIORITY,MESSAGE"
STOP = threading.Event()


def encode(entry):
    # Access lines can contain OAuth callback codes, state and signed URLs.
    message = entry.get("MESSAGE")
    if isinstance(message, str):
        message = re.sub(r"""\?[^\s"']+""", "?[redacted]", message)
        message = re.sub(r"(?i)\b(authorization|cookie|set-cookie|password|token|secret)\s*[:=].*",
                         r"\1=[redacted]", message)
        entry["MESSAGE"] = message
    else:
        entry["MESSAGE"] = "[non-text message]"
    return json.dumps(entry, separators=(",", ":")).encode() + b"\n"


def upload(data, last):
    stamp = last["__REALTIME_TIMESTAMP"]
    key = f'admin/{last["_BOOT_ID"]}/{stamp}-{uuid.uuid4().hex}.json.gz'
    subprocess.run(["aws", "s3", "cp", "-", f's3://{os.environ["LOG_BUCKET"]}/{key}',
                    "--only-show-errors"], input=gzip.compress(data), check=True, timeout=25)
    tmp = CURSOR.with_suffix(".tmp")
    tmp.write_text(last["__CURSOR"])
    tmp.replace(CURSOR)


def flush():
    cmd = ["journalctl", "--boot", "--no-pager", "--quiet", "--all", "--output=json",
           "--output-fields=" + FIELDS]
    if CURSOR.exists():
        cmd.append("--after-cursor=" + CURSOR.read_text())
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as journal:
        data = bytearray()
        for line in journal.stdout:
            last = json.loads(line)
            data.extend(encode(last))
            if len(data) >= 2 ** 20:
                upload(data, last)
                data.clear()
        if journal.wait():
            raise RuntimeError("journalctl failed")
        if data:
            upload(data, last)


def main():
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    # The seed installs the CLI. Read from the beginning of this boot once it is available.
    while not Path("/usr/bin/aws").exists() and not STOP.wait(2):
        pass
    while True:
        final = STOP.is_set()
        try:
            flush()
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"Journal archive failed ({type(exc).__name__}), retrying", flush=True)
            if final:
                time.sleep(2)
            else:
                STOP.wait(10)
            continue
        if final:
            return
        STOP.wait(30)


if __name__ == "__main__":
    main()
