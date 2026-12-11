"""Test del riconoscimento del display (nessun hardware richiesto)."""

from __future__ import annotations

import unittest

from ex540.vision import Frame, INVERT_DARK, INVERT_LIGHT, otsu_threshold, recognize
from tests.vision_fixtures import render

FULL = (0.0, 0.0, 1.0, 1.0)


class OtsuTest(unittest.TestCase):
    def test_bimodal_histogram(self) -> None:
        histogram = [0] * 256
        histogram[40] = 1000
        histogram[200] = 900
        threshold = otsu_threshold(histogram)
        self.assertGreaterEqual(threshold, 40)
        self.assertLess(threshold, 200)

    def test_empty_histogram(self) -> None:
        self.assertEqual(otsu_threshold([0] * 256), 127)


class FrameTest(unittest.TestCase):
    def test_rejects_wrong_size(self) -> None:
        with self.assertRaises(ValueError):
            Frame(4, 4, b"\x00" * 15)

    def test_rejects_empty(self) -> None:
        with self.assertRaises(ValueError):
            Frame(0, 4, b"")


class RecognitionTest(unittest.TestCase):
    CASES = (
        "13.879",
        "0.500",
        "-2.45",
        "-13.879",
        "12",
        "1",
        "0",
        "8",
        "123.4",
        "19.999",
        "0.002",
        "40.00",
    )

    def test_positive_lcd(self) -> None:
        for text in self.CASES:
            with self.subTest(text=text):
                frame = render(text).to_frame()
                result = recognize(frame, FULL)
                self.assertTrue(result.accepted, result.reason)
                self.assertEqual(result.text, text)
                self.assertAlmostEqual(result.value, float(text), places=6)
                self.assertGreaterEqual(result.confidence, 0.55)
                self.assertEqual(
                    result.decimals, len(text.split(".", 1)[1]) if "." in text else 0
                )

    def test_negative_lcd(self) -> None:
        """Display retroilluminato: segmenti chiari su fondo scuro."""
        for text in ("13.879", "-2.45", "0.500"):
            with self.subTest(text=text):
                frame = render(text, background=18, ink=225).to_frame()
                result = recognize(frame, FULL)
                self.assertTrue(result.accepted, result.reason)
                self.assertEqual(result.text, text)
                self.assertTrue(result.invert)

    def test_forced_polarity(self) -> None:
        frame = render("4.20").to_frame()
        self.assertEqual(recognize(frame, FULL, invert=INVERT_DARK).text, "4.20")
        # Polarita' forzata sbagliata: non deve uscire lo stesso numero.
        wrong = recognize(frame, FULL, invert=INVERT_LIGHT)
        self.assertNotEqual(wrong.text, "4.20")

    def test_noise_and_soft_focus(self) -> None:
        frame = render("13.879", noise=18, blur=1).to_frame()
        result = recognize(frame, FULL)
        self.assertTrue(result.accepted, result.reason)
        self.assertEqual(result.text, "13.879")

    def test_roi_is_applied(self) -> None:
        """Le cifre stanno in una sottoregione di un frame piu' grande."""
        inner = render("7.25").to_frame()
        width = inner.width + 120
        height = inner.height + 80
        canvas = bytearray([208]) * (width * height)
        for y in range(inner.height):
            row = (y + 40) * width + 60
            canvas[row : row + inner.width] = inner.gray[y * inner.width : (y + 1) * inner.width]
        frame = Frame(width, height, bytes(canvas))
        result = recognize(frame, (0.08, 0.1, 0.7, 0.75))
        self.assertTrue(result.accepted, result.reason)
        self.assertEqual(result.text, "7.25")
        for glyph in result.glyphs:
            self.assertGreaterEqual(glyph.x0, 60)
            self.assertLessEqual(glyph.x1, width)

    def test_solid_bar_is_not_a_one(self) -> None:
        """Una barra verticale continua (spigolo, bordo) sembra un 1 ma non lo e'."""
        width, height = 60, 120
        pixels = bytearray([200]) * (width * height)
        for y in range(10, 110):
            for x in range(25, 35):
                pixels[y * width + x] = 40
        result = recognize(Frame(width, height, bytes(pixels)), FULL)
        self.assertFalse(result.accepted)

    def test_blank_region_is_rejected(self) -> None:
        frame = Frame(120, 60, bytes([200]) * (120 * 60))
        result = recognize(frame, FULL)
        self.assertFalse(result.accepted)
        self.assertIsNone(result.value)
        self.assertTrue(result.reason)

    def test_filled_blob_is_rejected(self) -> None:
        """Una macchia piena (riflesso, bordo del display) non e' un 8."""
        width, height = 120, 60
        pixels = bytearray([205]) * (width * height)
        for y in range(10, 50):
            for x in range(40, 80):
                pixels[y * width + x] = 30
        result = recognize(Frame(width, height, bytes(pixels)), FULL)
        self.assertFalse(result.accepted)
        self.assertIsNone(result.value)

    def test_garbage_is_rejected(self) -> None:
        width, height = 90, 50
        pixels = bytearray()
        seed = 7
        for _ in range(width * height):
            seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
            pixels.append(seed % 256)
        result = recognize(Frame(width, height, bytes(pixels)), FULL)
        self.assertFalse(result.accepted)

    def test_confidence_threshold(self) -> None:
        frame = render("13.879", noise=18, blur=1).to_frame()
        strict = recognize(frame, FULL, min_confidence=0.99)
        self.assertFalse(strict.accepted)
        self.assertIn("soglia", strict.reason or "")

    def test_tiny_roi(self) -> None:
        frame = render("8").to_frame()
        result = recognize(frame, (0.4, 0.4, 0.001, 0.001))
        self.assertFalse(result.accepted)
        self.assertIn("piccola", result.reason or "")

    def test_glyphs_carry_segments(self) -> None:
        result = recognize(render("1").to_frame(), FULL)
        self.assertTrue(result.accepted)
        self.assertEqual(result.glyphs[0].segments, ("B", "C"))


if __name__ == "__main__":
    unittest.main()
