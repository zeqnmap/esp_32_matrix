import framebuf
import struct
import time
from machine import Pin, SPI

WIDTH = 320
HEIGHT = 240
BAND = 16
RAIN_X = 240
RAIN_Y = 6
RAIN_W = 80
RAIN_H = 40
SPI_HZ = 8000000
# Rotate the layout so it reads upright with the USB connector on the left.
USB_LEFT = 0xA8


def rgb(r, g, b):
    pixel = ((r & 248) << 8) | ((g & 252) << 3) | (b >> 3)
    return (pixel >> 8) | ((pixel & 255) << 8)


BLACK = 0
SURFACE = rgb(0, 17, 7)
DIM = rgb(88, 178, 113)
GREEN = rgb(65, 241, 112)
WHITE = rgb(196, 255, 207)
LINE = rgb(10, 58, 25)
AMBER = rgb(221, 175, 65)
TRAIL = (rgb(3, 29, 11), rgb(8, 52, 20), rgb(17, 90, 34), GREEN, WHITE)


class TelemetryDisplay:
    def __init__(self):
        self.cs = Pin(15, Pin.OUT, value=1)
        self.dc = Pin(2, Pin.OUT, value=1)
        self.backlight = Pin(21, Pin.OUT, value=0)
        self.spi = SPI(1, baudrate=1000000, sck=Pin(14), mosi=Pin(13), miso=Pin(12))
        self.panel_id = bytes(self.read(register)[0] for register in (0xDA, 0xDB, 0xDC))
        self.driver = "TFT 320x240"
        self.madctl = None
        self.pixel_format = None
        self.inverted = None
        self.buffer = bytearray(WIDTH * BAND * 2)
        self.surface = framebuf.FrameBuffer(self.buffer, WIDTH, BAND, framebuf.RGB565)
        self.glyph = framebuf.FrameBuffer(bytearray(8), 8, 8, framebuf.MONO_HLSB)
        self.rain_buffer = bytearray(RAIN_W * RAIN_H * 2)
        self.rain = framebuf.FrameBuffer(self.rain_buffer, RAIN_W, RAIN_H, framebuf.RGB565)
        self.frame = 0
        self.sample = None
        self.last = time.ticks_ms()
        self.stale = True
        self.initialize()

    def cmd(self, command, data=b""):
        self.dc(0)
        self.cs(0)
        self.spi.write(bytes((command,)))
        if data:
            self.dc(1)
            self.spi.write(data)
        self.cs(1)

    def read(self, command):
        self.dc(0)
        self.cs(0)
        self.spi.write(bytes((command,)))
        self.dc(1)
        result = self.spi.read(4, 0)
        self.cs(1)
        return result

    def initialize(self):
        self.cmd(0x01)
        time.sleep_ms(150)
        self.cmd(0x11)
        time.sleep_ms(150)
        self.cmd(0x28)
        self.cmd(0x36, bytes((USB_LEFT,)))
        self.cmd(0x3A, b"\x55")
        self.cmd(0x20)
        self.cmd(0x13)
        self.madctl = self.read(0x0B)[0]
        self.pixel_format = self.read(0x0C)[0]
        self.inverted = bool(self.read(0x09)[2] & 0x10)
        if self.madctl != USB_LEFT or self.pixel_format & 7 != 5 or self.inverted:
            raise OSError("TFT did not accept USB-left RGB565 mode with normal colors")
        self.spi.init(baudrate=SPI_HZ)
        self.draw()
        self.cmd(0x29)
        self.backlight(1)

    def pixels(self, x, y, width, height, data):
        self.cmd(0x2A, struct.pack(">HH", x, x + width - 1))
        self.cmd(0x2B, struct.pack(">HH", y, y + height - 1))
        self.dc(0)
        self.cs(0)
        self.spi.write(b"\x2c")
        self.dc(1)
        self.spi.write(data)
        self.cs(1)

    def text(self, value, x, y, color, size=1):
        if y >= BAND or y + 8 * size <= 0:
            return
        if size == 1:
            self.surface.text(value, x, y, color)
            return
        for char in value:
            self.glyph.fill(0)
            self.glyph.text(char, 0, 0, 1)
            for row in range(8):
                py = y + row * size
                if -size < py < BAND:
                    for col in range(8):
                        if self.glyph.pixel(col, row):
                            self.surface.fill_rect(x + col * size, py, size, size, color)
            x += 8 * size

    def update(self, sample):
        self.sample = sample
        self.last = time.ticks_ms()
        self.stale = False
        self.draw()

    def tick(self):
        if not self.stale and time.ticks_diff(time.ticks_ms(), self.last) > 8000:
            self.stale = True
            self.draw()
        self.animate()

    def draw(self):
        sample = self.sample or {}

        def value(key, suffix=""):
            metric = sample.get(key)
            return "--" if metric is None else str(metric) + suffix

        vpn = {"on": "ON", "off": "OFF", "tunnel": "UTUN"}.get(sample.get("vpn"), "--")
        tiles = (
            ("BATTERY", value("battery", "%"), sample.get("powerState", "")),
            ("CPU LOAD", value("cpu", "%"), value("cores", " CORES")),
            ("CPU TEMP", value("cpuTemp", "C"), "GPU " + value("gpuTemp", "C")),
            ("MEMORY", value("ramPercent", "%"), value("ramUsed") + " / " + value("ramTotal", " GB")),
            ("VPN", vpn, "MACOS NETWORK"),
            ("GPU LOAD", value("gpu", "%"), "DRAW " + value("watts", "W")),
        )
        for band_y in range(0, HEIGHT, BAND):
            self.surface.fill(BLACK)
            self.surface.hline(8, 48 - band_y, 304, LINE)
            self.surface.hline(8, 219 - band_y, 304, LINE)
            self.text("MATRIX", 10, 7 - band_y, GREEN, 4)
            self.text("MACBOOK AIR / APPLE M4" if sample.get("chip") == "Apple M4" else "MACBOOK / ESP32",
                      11, 37 - band_y, DIM)
            for i, (label, reading, detail) in enumerate(tiles):
                x = 8 + (i % 2) * 154
                y = 54 + (i // 2) * 55
                if band_y < y + 50 and band_y + BAND > y:
                    self.surface.fill_rect(x, y - band_y, 150, 50, SURFACE)
                    self.surface.hline(x, y - band_y, 150, LINE)
                    self.text(label, x + 6, y + 3 - band_y, DIM)
                    self.text(reading, x + 6, y + 13 - band_y, GREEN, 3)
                    self.text(detail, x + 6, y + 39 - band_y, WHITE)
            self.text("USB STANDBY" if self.stale else "USB LIVE",
                      10, 226 - band_y, AMBER if self.stale else GREEN)
            self.text(sample.get("clock", "")[:8], 248, 226 - band_y, WHITE)
            self.pixels(0, band_y, WIDTH, BAND, self.buffer)
        self.animate()

    def animate(self):
        self.frame = (self.frame + 1) % 512
        self.rain.fill(BLACK)
        for column in range(RAIN_W // 8):
            head = (self.frame * (1 + column % 2) + column * 11) % 13
            for tail, color in zip(range(4, -1, -1), TRAIL):
                row = head - tail
                if 0 <= row < RAIN_H // 8:
                    glyph = "0123456789ABCDEF"[(row * 13 + column * 7 + self.frame // 3) % 16]
                    self.rain.text(glyph, column * 8, row * 8, color)
        self.pixels(RAIN_X, RAIN_Y, RAIN_W, RAIN_H, self.rain_buffer)
