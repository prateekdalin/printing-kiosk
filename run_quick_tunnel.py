#!/usr/bin/env python3
"""Run a Cloudflare Quick Tunnel and publish its URL + QR for the kiosk page."""
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import qrcode
from urllib.request import urlopen
from urllib.error import HTTPError

PROJECT_DIR = Path(__file__).resolve().parent
STATIC_DIR = PROJECT_DIR / "static"
URL_FILE = STATIC_DIR / "kiosk-url.txt"
QR_FILE = STATIC_DIR / "kiosk-qr.png"
URL_PATTERN = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.I)

STATIC_DIR.mkdir(parents=True, exist_ok=True)

def remove_old_public_link():
    for path in (URL_FILE, QR_FILE):
        try:
            path.unlink()
        except FileNotFoundError:
            pass

def publish_url(url):
    # Write atomically so Flask never reads a half-written URL.
    tmp_url = URL_FILE.with_suffix(".tmp")
    tmp_url.write_text(url + "\n", encoding="utf-8")
    os.replace(tmp_url, URL_FILE)

    image = qrcode.make(url + "/")
    tmp_qr = QR_FILE.with_suffix(".tmp.png")
    image.save(tmp_qr, format="PNG")
    os.replace(tmp_qr, QR_FILE)
    print(f"\nKiosk upload URL: {url}/", flush=True)
    print(f"QR image saved to: {QR_FILE}", flush=True)

def main():
    remove_old_public_link()
    try:
        with urlopen("http://127.0.0.1:8081/", timeout=5) as response:
            if response.status != 200:
                return 1
    except HTTPError as exc:
        if exc.code != 503:  # Maintenance mode is an intentional response.
            return 1
    except OSError:
        print("Restricted public proxy not available", file=sys.stderr)
        return 1
    for path in ("/admin", "/kiosk", "/api/kiosk", "/admin/logs"):
        try:
            with urlopen("http://127.0.0.1:8081" + path, timeout=5):
                pass
        except HTTPError as exc:
            if exc.code == 403:
                continue
        except OSError:
            pass
        print("Public proxy did not block " + path, file=sys.stderr)
        return 1
    command = ["cloudflared", "tunnel", "--url", "http://127.0.0.1:8081"]
    print("Starting Cloudflare Quick Tunnel...", flush=True)
    print("Keep this terminal/process running while the public link is needed.\n", flush=True)

    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError:
        print("ERROR: cloudflared command was not found. Check its installation.", file=sys.stderr)
        return 1

    found_url = False
    try:
        assert process.stdout is not None
        for line in process.stdout:
            print(line, end="", flush=True)
            match = URL_PATTERN.search(line)
            if match and not found_url:
                publish_url(match.group(0))
                found_url = True
        return_code = process.wait()
        print(f"\ncloudflared exited with code {return_code}.", flush=True)
        return return_code
    except KeyboardInterrupt:
        print("\nStopping Cloudflare Quick Tunnel...", flush=True)
        process.send_signal(signal.SIGINT)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(timeout=5)
        return 0
    finally:
        # Do not leave an old QR visible after the tunnel has stopped.
        remove_old_public_link()

if __name__ == "__main__":
    raise SystemExit(main())
