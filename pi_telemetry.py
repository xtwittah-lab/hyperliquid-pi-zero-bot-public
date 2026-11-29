#!/usr/bin/env python3
"""
Raspberry Pi Zero W Hardware, Wi-Fi, LAN IP & Raspberry Pi Connect Telemetry Module (pi_telemetry.py)
Pure Python standard library — zero external dependencies.
"""
import os
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Dict

BASE_DIR = Path(__file__).resolve().parent
RPI_CONNECT_URL_PATH = BASE_DIR / "rpi_connect_url.txt"
RPI_CONNECT_STATUS_PATH = BASE_DIR / "rpi_connect_status.txt"


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def get_pi_hardware_telemetry() -> Dict[str, Any]:
    hostname = socket.gethostname()
    lan_ip = get_lan_ip()
    board_model = ""
    try:
        model_path = Path("/proc/device-tree/model")
        if model_path.exists():
            board_model = model_path.read_bytes().replace(b"\x00", b"").decode("utf-8", errors="replace").strip()
    except Exception:
        pass

    # CPU Temperature (°C)
    cpu_temp_c = None
    try:
        t_path = Path("/sys/class/thermal/thermal_zone0/temp")
        if t_path.exists():
            cpu_temp_c = round(int(t_path.read_text().strip()) / 1000.0, 1)
    except Exception:
        pass

    # RAM & Swap (/proc/meminfo)
    ram_total_mb = 0.0
    ram_avail_mb = 0.0
    ram_used_mb = 0.0
    ram_pct = 0.0
    swap_total_mb = 0.0
    swap_free_mb = 0.0
    swap_used_mb = 0.0
    try:
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            kv: Dict[str, int] = {}
            for line in meminfo.read_text().splitlines():
                parts = line.split(":")
                if len(parts) == 2:
                    k = parts[0].strip()
                    v_str = parts[1].strip().split()[0]
                    kv[k] = int(v_str)
            tot_kb = kv.get("MemTotal", 0)
            avail_kb = kv.get("MemAvailable", kv.get("MemFree", 0))
            used_kb = max(0, tot_kb - avail_kb)
            ram_total_mb = round(tot_kb / 1024.0, 1)
            ram_avail_mb = round(avail_kb / 1024.0, 1)
            ram_used_mb = round(used_kb / 1024.0, 1)
            ram_pct = round((used_kb / tot_kb) * 100.0, 1) if tot_kb > 0 else 0.0

            st_kb = kv.get("SwapTotal", 0)
            sf_kb = kv.get("SwapFree", 0)
            swap_total_mb = round(st_kb / 1024.0, 1)
            swap_free_mb = round(sf_kb / 1024.0, 1)
            swap_used_mb = round(max(0, st_kb - sf_kb) / 1024.0, 1)
    except Exception:
        pass

    # Uptime (/proc/uptime)
    uptime_sec = 0.0
    uptime_str = "—"
    try:
        up_path = Path("/proc/uptime")
        if up_path.exists():
            uptime_sec = float(up_path.read_text().split()[0])
            days = int(uptime_sec // 86400)
            hours = int((uptime_sec % 86400) // 3600)
            mins = int((uptime_sec % 3600) // 60)
            if days > 0:
                uptime_str = f"{days}d {hours}h {mins}m"
            else:
                uptime_str = f"{hours}h {mins}m"
    except Exception:
        pass

    # Load Average (/proc/loadavg)
    load_1m = 0.0
    try:
        la_path = Path("/proc/loadavg")
        if la_path.exists():
            load_1m = round(float(la_path.read_text().split()[0]), 2)
    except Exception:
        pass

    # Wi-Fi Signal (/proc/net/wireless)
    wifi_signal_dbm = None
    wifi_link_quality = None
    try:
        w_path = Path("/proc/net/wireless")
        if w_path.exists():
            for line in w_path.read_text().splitlines():
                if "wlan0:" in line:
                    cols = line.split()
                    if len(cols) >= 4:
                        wifi_link_quality = float(cols[2].rstrip("."))
                        wifi_signal_dbm = float(cols[3].rstrip("."))
    except Exception:
        pass

    # Raspberry Pi Connect status & sign-in URL
    rpi_connect_url = ""
    rpi_connect_status = ""
    try:
        if RPI_CONNECT_URL_PATH.exists():
            rpi_connect_url = RPI_CONNECT_URL_PATH.read_text(encoding="utf-8", errors="replace").strip()
        if RPI_CONNECT_STATUS_PATH.exists():
            rpi_connect_status = RPI_CONNECT_STATUS_PATH.read_text(encoding="utf-8", errors="replace").strip()
        elif Path("/usr/bin/rpi-connect").exists():
            res = subprocess.run(
                ["/usr/bin/rpi-connect", "status"],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            if res.returncode == 0 and res.stdout.strip():
                rpi_connect_status = res.stdout.strip()
    except Exception:
        pass

    is_raspberry_pi = bool("Raspberry Pi" in board_model or Path("/boot/firmware/config.txt").exists())

    return {
        "is_raspberry_pi": is_raspberry_pi,
        "board_model": board_model or ("Raspberry Pi Zero W" if is_raspberry_pi else platform.machine() if "platform" in globals() else "Linux"),
        "hostname": hostname,
        "lan_ip": lan_ip,
        "dashboard_lan_url": f"http://{lan_ip}:8765",
        "dashboard_mdns_url": f"http://{hostname}.local:8765",
        "cpu_temp_c": cpu_temp_c,
        "ram_used_mb": ram_used_mb,
        "ram_total_mb": ram_total_mb,
        "ram_avail_mb": ram_avail_mb,
        "ram_pct": ram_pct,
        "swap_used_mb": swap_used_mb,
        "swap_total_mb": swap_total_mb,
        "uptime_seconds": round(uptime_sec, 0),
        "uptime_str": uptime_str,
        "load_1m": load_1m,
        "wifi_signal_dbm": wifi_signal_dbm,
        "wifi_link_quality": wifi_link_quality,
        "rpi_connect_signin_url": rpi_connect_url,
        "rpi_connect_status": rpi_connect_status,
    }
