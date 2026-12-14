"""Check the committed RGBA PNGs without an image library."""

from pathlib import Path
from struct import unpack
import unittest
from zlib import crc32, decompress

BRAND = Path(__file__).resolve().parents[1] / "custom_components/bridgeos/brand"


class BrandTests(unittest.TestCase):
    def test_assets(self):
        expected = {
            f"{prefix}{mark}{suffix}.png": (w * scale, h * scale)
            for prefix in ("", "dark_")
            for mark, w, h in (("icon", 256, 256), ("logo", 512, 128))
            for suffix, scale in (("", 1), ("@2x", 2))
        }
        self.assertEqual({p.name for p in BRAND.glob("*.png")}, set(expected))
        for filename, (width, height) in expected.items():
            with self.subTest(filename=filename):
                with (BRAND / filename).open("rb") as stream:
                    self.assertEqual(stream.read(8), b"\x89PNG\r\n\x1a\n")
                    for tag in (b"IHDR", b"IDAT", b"IEND"):
                        size, kind = unpack(">I4s", stream.read(8))
                        self.assertEqual(kind, tag)
                        data = stream.read(size)
                        self.assertEqual(unpack(">I", stream.read(4))[0], crc32(kind + data))
                        if kind == b"IHDR":
                            self.assertEqual(unpack(">IIBBBBB", data),
                                             (width, height, 8, 6, 0, 0, 0))
                        elif kind == b"IDAT":
                            raw = decompress(data)
                        else:
                            self.assertEqual(data, b"")
                    self.assertEqual(stream.read(), b"")
                stride = 1 + width * 4
                self.assertEqual(len(raw), stride * height)
                self.assertEqual(set(raw[::stride]), {0})
                pixels = b"".join(raw[i + 1:i + stride] for i in range(0, len(raw), stride))
                self.assertEqual((min(pixels[3::4]), max(pixels[3::4])), (0, 255))
                for color in ("f7931a", "22c55e"):
                    self.assertIn(bytes.fromhex(color + "ff"), pixels)
