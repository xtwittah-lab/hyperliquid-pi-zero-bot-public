#!/usr/bin/env python3
"""
Raspberry Pi Zero W Boot & Raspberry Pi Connect Auto-Provisioning Daemon (pi_connect_onboot.py)
1. Waits for Wi-Fi / LAN IP + internet connectivity.
2. Ensures `rpi-connect-lite` is active for user `pi` (`loginctl enable-linger pi`, `rpi-connect on`).
3. If not yet signed in to Raspberry Pi Connect, runs `rpi-connect signin` and captures the verification URL
   (`https://connect.raspberrypi.com/verify/...`) into `/home/pi/hyperliquid-bot/rpi_connect_url.txt`
   and `/boot/firmware/RPI_CONNECT_SIGNIN_URL.txt` so it appears on the Live Dashboard banner AND is sent via Webhook.
4. Sends a `BOOT_PI_ZERO_W` webhook (only if HL_WEBHOOK_URL is set) with the LAN IP, dashboard URL, and Raspberry Pi Connect sign-in URL.
"""
import os
import re
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
vendor_dir = BASE_DIR / "vendor"
if vendor_dir.exists() and str(vendor_dir) not in sys.path:
    sys.path.insert(0, str(vendor_dir))

import pi_telemetry
import bot as hl_bot_mod

URL_FILE = BASE_DIR / "rpi_connect_url.txt"
STATUS_FILE = BASE_DIR / "rpi_connect_status.txt"
BOOT_URL_FILE = Path("/boot/firmware/RPI_CONNECT_SIGNIN_URL.txt")


def run_as_pi(cmd: list, timeout: float = 20.0) -> str:
    env = os.environ.copy()
    env["XDG_RUNTIME_DIR"] = "/run/user/1000"
    env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/run/user/1000/bus"
    try:
        if os.geteuid() == 0:
            full_cmd = ["runuser", "-u", "pi", "--", "env", "XDG_RUNTIME_DIR=/run/user/1000", "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus"] + cmd
        else:
            full_cmd = cmd
        res = subprocess.run(full_cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return (res.stdout or "") + "\n" + (res.stderr or "")
    except Exception as e:
        return str(e)


def ensure_rpi_connect_url() -> str:
    subprocess.run(["loginctl", "enable-linger", "pi"], capture_output=True)
    run_as_pi(["/usr/bin/rpi-connect", "on"], timeout=15.0)
    time.sleep(2)
    status_out = run_as_pi(["/usr/bin/rpi-connect", "status"], timeout=10.0).strip()
    try:
        STATUS_FILE.write_text(status_out, encoding="utf-8")
    except Exception:
        pass

    if "Signed in: yes" in status_out:
        try:
            if URL_FILE.exists():
                URL_FILE.unlink()
        except Exception:
            pass
        return "SIGNED_IN"

    # Start `rpi-connect signin` and capture the verification URL from stdout before it waits for user completion
    env = os.environ.copy()
    env["XDG_RUNTIME_DIR"] = "/run/user/1000"
    env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/run/user/1000/bus"
    cmd = ["/usr/bin/rpi-connect", "signin"]
    if os.geteuid() == 0:
        cmd = ["runuser", "-u", "pi", "--", "env", "XDG_RUNTIME_DIR=/run/user/1000", "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus"] + cmd

    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
        captured = ""
        t0 = time.time()
        while time.time() - t0 < 15.0:
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    break
                time.sleep(0.2)
                continue
            captured += line
            m = re.search(r"https://connect\.raspberrypi\.com/verify/[A-Za-z0-9-]+", captured)
            if m:
                signin_url = m.group(0)
                URL_FILE.write_text(signin_url, encoding="utf-8")
                try:
                    BOOT_URL_FILE.write_text(signin_url + "\n", encoding="utf-8")
                except Exception:
                    pass
                return signin_url
    except Exception as e:
        return f"ERROR: {e}"
    return ""


def main() -> None:
    # Wait up to 90s for LAN IP
    for _ in range(45):
        ip = pi_telemetry.get_lan_ip()
        if ip and ip != "127.0.0.1":
            break
        time.sleep(2)

    # Ensure Wi-Fi power saving is OFF
    subprocess.run(["/usr/sbin/iw", "dev", "wlan0", "set", "power_save", "off"], capture_output=True)

    signin_url = ""
    if Path("/usr/bin/rpi-connect").exists():
        signin_url = ensure_rpi_connect_url()

    hw = pi_telemetry.get_pi_hardware_telemetry()
    hl_bot_mod.notify_webhook(
        "BOOT_PI_ZERO_W",
        {
            "message": "🍓 Raspberry Pi Zero W is online 24/7 (Power-Only Headless Mode)!",
            "dashboard_lan_url": hw.get("dashboard_lan_url"),
            "dashboard_mdns_url": hw.get("dashboard_mdns_url"),
            "rpi_connect_signin_url": signin_url or hw.get("rpi_connect_signin_url"),
            "rpi_connect_status": hw.get("rpi_connect_status"),
            "pi_hardware": hw,
        },
    )


if __name__ == "__main__":
    main()
