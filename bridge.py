"""Relay local Mac telemetry through the Matrix Link firmware over USB."""

import argparse
import base64
from datetime import datetime
import glob
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import threading
import time

import serial

ROOT = Path(__file__).resolve().parent
MACMON = ROOT / "tools" / "macmon"
GIB = 1024 ** 3
PERIOD = 2
LIVE_TTL = 7


def command(*args):
    return subprocess.check_output(args, timeout=3, stderr=subprocess.DEVNULL)


def sysctl(key, default=""):
    try:
        return command("/usr/sbin/sysctl", "-n", key).decode().strip()
    except (OSError, subprocess.SubprocessError):
        return default


def vpn_state():
    try:
        services = command("/usr/sbin/scutil", "--nc", "list").decode()
        names = re.findall(r'\(Connected\).*? VPN [^"]*"([^"]+)"', services)
        if names:
            return "on", " / ".join(names)[:100]
        network = command("/usr/sbin/scutil", "--nwi").decode()
        interfaces = re.search(r"^Network interfaces:(.*)$", network, re.M)
        if interfaces and re.search(r"\butun\d+\b", interfaces[1]):
            return "tunnel", None
        return "off", None
    except (OSError, subprocess.SubprocessError):
        return None, None


def battery_cycles():
    try:
        plist = plistlib.loads(command("/usr/sbin/ioreg", "-r", "-n", "AppleSmartBattery", "-d", "1", "-a"))
        return plist[0].get("CycleCount") if plist else None
    except (OSError, ValueError, plistlib.InvalidFileException, subprocess.SubprocessError):
        return None


def rounded(value, digits=0):
    return round(value, digits) if value is not None and digits else round(value) if value is not None else None


def percent(ratio):
    return rounded(ratio * 100) if ratio is not None else None


class Mac:
    def __init__(self):
        self.model = sysctl("hw.model", "Mac")
        try:
            hardware = command("/usr/sbin/system_profiler", "SPHardwareDataType").decode()
            model_name = re.search(r"Model Name:\s*(.+)", hardware)
        except (OSError, subprocess.SubprocessError):
            model_name = None
        self.specs = {
            "modelName": model_name[1].strip() if model_name else self.model,
            "model": self.model,
            "chip": sysctl("machdep.cpu.brand_string", "Apple Silicon"),
            "cores": int(sysctl("hw.ncpu", "0")),
            "macos": command("/usr/bin/sw_vers", "-productVersion").decode().strip(),
        }
        self.cycles = battery_cycles()

    def sample(self, metrics):
        now = datetime.now().astimezone()
        memory = metrics.get("memory") or {}
        temperatures = metrics.get("temp") or {}
        used = memory.get("ram_usage")
        total = memory.get("ram_total")
        vpn, vpn_name = vpn_state()
        disk = os.statvfs("/System/Volumes/Data")
        return {
            **self.specs,
            "sample": time.time_ns(),
            "clock": now.strftime("%H:%M:%S"),
            "time": now.isoformat(timespec="seconds"),
            "battery": metrics.get("battery_percent"),
            "powerState": (
                "CHARGING" if metrics.get("battery_charging") else
                "AC POWER" if metrics.get("battery_plugged") else "ON BATTERY"
            ),
            "cycles": self.cycles,
            "cpu": percent(metrics.get("cpu_usage_pct")),
            "gpu": percent(metrics.get("gpu_active_ratio")),
            "cpuTemp": rounded(temperatures.get("cpu_temp_avg"), 1),
            "gpuTemp": rounded(temperatures.get("gpu_temp_avg"), 1),
            "ramPercent": percent(used / total) if used is not None and total else None,
            "ramUsed": rounded(used / GIB, 1) if used is not None else None,
            "ramTotal": rounded(total / GIB) if total else None,
            "vpn": vpn,
            "vpnName": vpn_name,
            "watts": rounded(metrics.get("sys_power"), 1),
            "netIn": metrics.get("net_in"),
            "netOut": metrics.get("net_out"),
            "diskFree": rounded(disk.f_bavail * disk.f_frsize / 1e9, 1),
            "uptime": metrics.get("uptime"),
        }


class Link:
    def __init__(self, path):
        self.path = path
        self.panel = None
        self.telemetry = None
        self.ack_at = 0
        self.error = "Connecting to ESP32"

    def path_for_connection(self):
        if self.path:
            if os.path.exists(self.path):
                return self.path
        ports = sorted(glob.glob("/dev/cu.usbserial-*"))
        if len(ports) == 1:
            return ports[0]
        raise OSError("ESP32 serial port unavailable")

    @staticmethod
    def receive(port, timeout=7):
        deadline = time.monotonic() + timeout
        pending = b""
        while time.monotonic() < deadline:
            chunk = port.read(min(port.in_waiting or 1, 4096))
            parts = (pending + chunk).split(b"\n")
            pending = parts.pop()[-4096:]
            for line in parts:
                if line.startswith(b"MATRIX "):
                    yield line[7:].rstrip(b"\r")
        raise TimeoutError("ESP32 response timed out")

    def get_panel(self, port):
        port.write(b"\nPANEL\n")
        chunks = bytearray()
        for line in self.receive(port):
            if line.startswith(b"UI "):
                chunks.extend(base64.b64decode(line[3:], validate=True))
                if len(chunks) > 65536:
                    raise ValueError("ESP32 panel too large")
            elif line == b"END" and chunks.startswith(b"<!doctype html>"):
                return bytes(chunks)
        raise TimeoutError("ESP32 panel unavailable")

    def send_sample(self, port, sample):
        payload = json.dumps(sample, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()
        if len(payload) + 4 > 1536:
            raise ValueError("Telemetry packet exceeds UART limit")
        packet = b"\nPUT " + payload + b"\n"
        # Console UART can pause while the ESP32 paints the TFT.
        for offset in range(0, len(packet), 48):
            port.write(packet[offset:offset + 48])
            time.sleep(0.015)
        for line in self.receive(port):
            if line.startswith(b"DATA "):
                received = json.loads(line[5:])
                if received.get("sample") == sample["sample"] and received.get("esp"):
                    return received
            elif line.startswith(b"ERR "):
                raise ValueError(line.decode())
        raise TimeoutError("ESP32 telemetry reply unavailable")

    def run(self):
        mac = Mac()
        while True:
            try:
                port = serial.Serial(baudrate=115200, timeout=0.25, write_timeout=2, exclusive=True)
                port.dtr = port.rts = False
                port.port = self.path_for_connection()
                with port:
                    port.reset_input_buffer()
                    try:
                        self.panel = self.get_panel(port)
                    except TimeoutError:
                        port.rts = True
                        time.sleep(0.15)
                        port.rts = False
                        time.sleep(1.2)
                        port.reset_input_buffer()
                        self.panel = self.get_panel(port)
                    with subprocess.Popen(
                        [str(MACMON), "pipe", "-i", str(PERIOD * 1000)],
                        stdout=subprocess.PIPE,
                        text=True,
                    ) as process:
                        try:
                            for raw in process.stdout:
                                self.telemetry = self.send_sample(port, mac.sample(json.loads(raw)))
                                self.ack_at = time.monotonic()
                                self.error = None
                            raise OSError("macmon stopped")
                        finally:
                            if process.poll() is None:
                                process.terminate()
            except (OSError, ValueError, serial.SerialException) as error:
                self.ack_at = 0
                self.error = str(error)
                print(self.error, flush=True)
                time.sleep(2)

    def state(self):
        return {
            "live": time.monotonic() - self.ack_at < LIVE_TTL and self.ack_at > 0,
            "telemetry": self.telemetry,
        }


def serve(link, port):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host") not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
                self.send_error(403)
                return
            if self.path == "/api/status":
                body = json.dumps(link.state()).encode()
                self.reply(200, "application/json", body)
            elif self.path == "/" and link.panel:
                self.reply(200, "text/html; charset=utf-8", link.panel)
            elif self.path == "/":
                self.reply(503, "text/html; charset=utf-8", (
                    '<!doctype html><html lang="ru"><meta charset="utf-8"><meta http-equiv="refresh" content="2">'
                    '<title>Matrix Link</title><body style="background:#06120a;color:#63ff89;font:16px monospace;'
                    'padding:48px"><h1>MATRIX LINK</h1><p>Ожидание панели по USB…</p></body></html>'
                ).encode())
            else:
                self.send_error(404)

        def reply(self, status, content_type, body):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"Matrix Link at http://127.0.0.1:{port}", flush=True)
        threading.Thread(target=link.run, daemon=True).start()
        server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", help="ESP32 USB serial device")
    parser.add_argument("--port", type=int, default=8765, help="Local dashboard port")
    args = parser.parse_args()
    serve(Link(args.device), args.port)
