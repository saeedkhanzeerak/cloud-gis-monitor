#!/usr/bin/env python3
"""Reports an edge collector to the monitor. Needs only Python 3.9 or later.

    MONITOR_URL=https://monitor.example.org NODE_ID=edge-01 NODE_TOKEN=... python3 heartbeat.py

Create the token with `gismon token edge-01`. Set QUEUE_DIR to count files waiting to upload.
"""

import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request

INTERVAL = float(os.environ.get("INTERVAL", "30"))


def measure() -> dict:
    usage = shutil.disk_usage(os.environ.get("DISK_PATH", "/"))
    beat = {"disk_pct": round(100 * usage.used / (usage.used + usage.free), 1)}
    if queue := os.environ.get("QUEUE_DIR"):
        beat["queue_depth"] = sum(1 for entry in os.scandir(queue) if entry.is_file())
    if version := os.environ.get("COLLECTOR_VERSION"):
        beat["version"] = version
    return beat


def send(url: str, node: str, token: str, beat: dict) -> None:
    request = urllib.request.Request(  # noqa: S310 - the URL is checked in main
        f"{url.rstrip('/')}/api/v1/nodes/{node}/heartbeat",
        data=json.dumps(beat).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10):  # noqa: S310
        pass


def main() -> None:
    url, token = os.environ["MONITOR_URL"], os.environ["NODE_TOKEN"]
    node = os.environ["NODE_ID"]
    if not url.startswith(("http://", "https://")):
        sys.exit("MONITOR_URL must start with http:// or https://")
    while True:
        try:
            send(url, node, token, measure())
        except urllib.error.HTTPError as e:
            print(f"heartbeat refused: HTTP {e.code}", file=sys.stderr, flush=True)
            if e.code in (401, 404, 409):
                sys.exit(1)  # Wrong token or node: trying again cannot help.
        except OSError as e:
            print(f"heartbeat failed, will retry: {e}", file=sys.stderr, flush=True)
        if "--once" in sys.argv:
            return
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
