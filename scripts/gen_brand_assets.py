"""Regenerate the BridgeOS brand PNGs using only the standard library."""

from math import ceil, cos, pi, sin
from pathlib import Path
from struct import pack
from zlib import compress, crc32

DEST = Path(__file__).resolve().parents[1] / "custom_components/bridgeos/brand"
SS = 4
PLATE, BORDER, LIGHT, INK, ORANGE, GREEN, CHAMBER = range(1, 8)
COLORS = [b"\0\0\0\0"] + [
    bytes.fromhex(rgb + "ff") for rgb in (
        "08090a", "20252d", "eceff4", "0f1114", "f7931a", "22c55e", "0e1013"
    )
]


def chunk(tag, data):
    return pack(">I", len(data)) + tag + data + pack(">I", crc32(tag + data))


class Canvas:
    """Palette-indexed supersamples with even-odd polygon fills."""

    def __init__(self, width, height, scale):
        self.scale = SS * scale
        self.width = width * scale
        self.height = height * scale
        self.rows = [bytearray(self.width * SS) for _ in range(self.height * SS)]

    def fill(self, color, *contours):
        crossings = {}
        for path in contours:
            points = [(x * self.scale, y * self.scale) for x, y in path]
            for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1]):
                start, end = sorted((ceil(y1 - 0.5), ceil(y2 - 0.5)))
                for y in range(start, end):
                    x = x1 + (y + 0.5 - y1) * (x2 - x1) / (y2 - y1)
                    crossings.setdefault(y, []).append(ceil(x - 0.5))
        for y, xs in crossings.items():
            xs.sort()
            for left, right in zip(xs[::2], xs[1::2]):
                self.rows[y][left:right] = bytes([color]) * (right - left)

    def png(self):
        # Average in premultiplied space so transparent edges retain their hue.
        raw = bytearray()
        for y in range(0, len(self.rows), SS):
            raw.append(0)  # PNG filter None
            rows = self.rows[y:y + SS]
            for x in range(0, self.width * SS, SS):
                block = b"".join(row[x:x + SS] for row in rows)
                if block.count(block[0]) == SS * SS:
                    raw.extend(COLORS[block[0]])
                    continue
                opaque = [COLORS[i] for i in block if i]
                for channel in range(3):
                    raw.append(round(sum(c[channel] for c in opaque) / len(opaque)))
                raw.append(round(255 * len(opaque) / (SS * SS)))
        header = pack(">IIBBBBB", self.width, self.height, 8, 6, 0, 0, 0)
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                + chunk(b"IDAT", compress(raw, 9)) + chunk(b"IEND", b""))


def plate(canvas, inset, color):
    radius = 128 - (inset - 32)
    points = []
    for corner, (cx, cy) in enumerate(((864, 864), (160, 864), (160, 160), (864, 160))):
        for step in range(33):
            angle = (corner + step / 32) * pi / 2
            points.append(((cx + radius * cos(angle)) / 4, (cy + radius * sin(angle)) / 4))
    canvas.fill(color, points)


def emblem(canvas, center, scale, pillars, chamber):
    def rect(color, x, y, w, h):
        canvas.fill(color, [
            (center + (u - 512) * scale, center + (v - 512) * scale)
            for u, v in ((x, y), (x + w, y), (x + w, y + h), (x, y + h))
        ])

    for x in (260, 698):
        rect(pillars, x, 246, 66, 532)
    for x in (444, 538):
        for y in (196, 714):
            rect(ORANGE, x, y, 42, 114)
    for y in (310, 652):
        rect(ORANGE, 260, y, 504, 62)
    rect(ORANGE, 200, 481, 624, 62)
    # A 14-unit stroke centered on the 160-unit chamber.
    rect(ORANGE, 425, 425, 174, 174)
    rect(chamber, 439, 439, 146, 146)
    rect(GREEN, 478, 478, 68, 68)


# Clockwise outlines and counters on a 58-unit cap height.
GLYPHS = {
    "B": [
        [(0, 0), (36, 0), (45, 9), (45, 23), (39, 29), (46, 36), (46, 49),
         (37, 58), (0, 58)],
        [(11, 10), (31, 10), (34, 13), (34, 21), (31, 24), (11, 24)],
        [(11, 34), (32, 34), (35, 37), (35, 45), (32, 48), (11, 48)],
    ],
    "R": [
        [(0, 0), (36, 0), (45, 9), (45, 28), (36, 37), (33, 37), (47, 58),
         (34, 58), (20, 37), (11, 37), (11, 58), (0, 58)],
        [(11, 10), (31, 10), (34, 13), (34, 24), (31, 27), (11, 27)],
    ],
    "I": [[(0, 0), (11, 0), (11, 58), (0, 58)]],
    "D": [
        [(0, 0), (34, 0), (46, 12), (46, 46), (34, 58), (0, 58)],
        [(11, 10), (29, 10), (35, 16), (35, 42), (29, 48), (11, 48)],
    ],
    "G": [[(10, 0), (37, 0), (46, 9), (46, 18), (35, 18), (35, 14),
           (31, 10), (15, 10), (11, 14), (11, 44), (15, 48), (31, 48),
           (35, 44), (35, 35), (23, 35), (23, 25), (46, 25), (46, 49),
           (37, 58), (10, 58), (0, 48), (0, 10)]],
    "E": [[(0, 0), (41, 0), (41, 10), (11, 10), (11, 24), (37, 24),
           (37, 34), (11, 34), (11, 48), (41, 48), (41, 58), (0, 58)]],
    "O": [
        [(10, 0), (36, 0), (46, 10), (46, 48), (36, 58), (10, 58), (0, 48), (0, 10)],
        [(15, 10), (31, 10), (35, 14), (35, 44), (31, 48), (15, 48), (11, 44), (11, 14)],
    ],
    "S": [[(9, 0), (35, 0), (44, 9), (44, 17), (33, 17), (33, 13),
           (30, 10), (14, 10), (11, 13), (11, 21), (14, 24), (35, 24),
           (44, 33), (44, 49), (35, 58), (9, 58), (0, 49), (0, 41),
           (11, 41), (11, 45), (14, 48), (30, 48), (33, 45), (33, 37),
           (30, 34), (9, 34), (0, 25), (0, 9)]],
}


def logo(dark, scale):
    canvas = Canvas(512, 128, scale)
    ink = LIGHT if dark else INK
    emblem(canvas, 64, 104 / 632, ink, CHAMBER if dark else PLATE)
    left = 136
    for letter in "BRIDGEOS":
        paths = [[(left + x, 27 + y) for x, y in path] for path in GLYPHS[letter]]
        canvas.fill(ORANGE if letter in "OS" else ink, *paths)
        right = max(x for x, _ in paths[0])
        left = right + 5
    canvas.fill(GREEN, [(136, 97), (right, 97), (right, 101), (136, 101)])
    return canvas.png()


def icon(dark, scale):
    canvas = Canvas(256, 256, scale)
    if dark:
        emblem(canvas, 128, 208 / 632, LIGHT, CHAMBER)
    else:
        plate(canvas, 32, BORDER)
        plate(canvas, 34, PLATE)
        emblem(canvas, 128, 0.25, LIGHT, PLATE)
    return canvas.png()


def main():
    DEST.mkdir(parents=True, exist_ok=True)
    for dark, prefix in ((False, ""), (True, "dark_")):
        for scale, suffix in ((1, ""), (2, "@2x")):
            for name, render in (("icon", icon), ("logo", logo)):
                (DEST / f"{prefix}{name}{suffix}.png").write_bytes(render(dark, scale))


if __name__ == "__main__":
    main()
