import gc
import json
import select
import sys
import time
from binascii import b2a_base64

POLL = select.poll()
POLL.register(sys.stdin, select.POLLIN)
PREFIX = "MATRIX "
LIMIT = 1536
sequence = 0
try:
    from display import TelemetryDisplay
    screen = TelemetryDisplay()
except (ImportError, OSError, ValueError, MemoryError) as error:
    print(PREFIX + "DISPLAY " + str(error))
    screen = None



def send_panel():
    with open("panel.html", "rb") as panel:
        while True:
            chunk = panel.read(192)
            if not chunk:
                break
            print(PREFIX + "UI " + b2a_base64(chunk).decode().strip())
    print(PREFIX + "END")


def relay(payload):
    global sequence
    try:
        sample = json.loads(payload)
    except ValueError:
        print(PREFIX + "ERR invalid JSON")
        return
    if not isinstance(sample, dict) or "sample" not in sample:
        print(PREFIX + "ERR invalid sample")
        return
    sequence += 1
    if screen:
        screen.update(sample)
    sample["esp"] = {
        "chip": "ESP32-D0WD-V3",
        "seq": sequence,
        "heap": gc.mem_free(),
        "screen": screen.driver if screen else None,
        "lcdId": screen.panel_id.hex() if screen else None,
        "madctl": screen.madctl if screen else None,
        "pixelFormat": screen.pixel_format if screen else None,
        "inverted": screen.inverted if screen else None,
    }
    print(PREFIX + "DATA " + json.dumps(sample))


def run():
    line = []
    overflow = False
    last_frame = time.ticks_ms()
    while True:
        if not POLL.poll(25):
            now = time.ticks_ms()
            if screen and time.ticks_diff(now, last_frame) >= 180:
                screen.tick()
                last_frame = now
            continue
        char = sys.stdin.read(1)
        if char in ("\r", "\n"):
            if not overflow and line:
                command = "".join(line)
                line.clear()
                if command == "PANEL":
                    send_panel()
                elif command.startswith("PUT "):
                    relay(command[4:])
            line.clear()
            overflow = False
        elif len(line) < LIMIT and not overflow:
            line.append(char)
        else:
            overflow = True


print(PREFIX + "READY 1")
run()
