"""Test del protocollo su frame realmente catturati dal ricevitore."""

from __future__ import annotations

import unittest

from ex540.protocol import (
    DecodeError,
    FrameParser,
    compute_lrc,
    decode_frame,
)

# Frame reali catturati da /dev/ttyUSB0 mentre il multimetro misurava una
# batteria in carica (funzione 1 = V DC, modo 0, range 2 -> 3 decimali).
REAL_FRAMES = [
    ("00363702010090", 13.879),
    ("00377a0201004c", 14.202),
    ("00377f02010047", 14.207),
    ("0037e8020100de", 14.312),
    ("0037ca020100fc", 14.282),
    ("0037f4020100d2", 14.324),
]


def nibbles_from_hex(text: str) -> list[int]:
    return [int(char, 16) for char in text]


def build_frame(
    function: int,
    mode: int,
    range_: int,
    raw: int,
    flags6: int = 0,
    flags10: int = 0,
    stored: bool = False,
) -> list[int]:
    """Costruisce un frame valido (LRC calcolato) a partire dai campi."""
    nibbles = [0] * 14
    nibbles[2] = (raw >> 12) & 0xF
    nibbles[3] = (raw >> 8) & 0xF
    nibbles[4] = (raw >> 4) & 0xF
    nibbles[5] = raw & 0xF
    nibbles[6] = flags6
    nibbles[7] = range_ | (0x8 if stored else 0x0)
    nibbles[8] = mode
    nibbles[9] = function
    nibbles[10] = flags10
    lrc = compute_lrc(nibbles)
    nibbles[12] = lrc >> 4
    nibbles[13] = lrc & 0xF
    return nibbles


def to_wire(nibbles: list[int]) -> bytes:
    """Serializza i nibble come byte con indice nel nibble alto."""
    return bytes(((index + 1) << 4) | value for index, value in enumerate(nibbles))


class TestRealFrames(unittest.TestCase):
    def test_checksum_matches_received_frames(self) -> None:
        for hex_frame, _ in REAL_FRAMES:
            nibbles = nibbles_from_hex(hex_frame)
            self.assertEqual(
                compute_lrc(nibbles),
                (nibbles[12] << 4) | nibbles[13],
                msg=f"LRC inatteso per {hex_frame}",
            )

    def test_decodes_real_values(self) -> None:
        for hex_frame, expected in REAL_FRAMES:
            reading = decode_frame(nibbles_from_hex(hex_frame))
            self.assertAlmostEqual(reading.value, expected, places=6)
            self.assertEqual(reading.unit, "V DC")
            self.assertEqual(reading.decimals, 3)
            self.assertEqual(reading.function, 1)
            self.assertEqual(reading.mode, 0)
            self.assertEqual(reading.range, 2)
            self.assertEqual(reading.flags, ())
            self.assertFalse(reading.overload)


class TestDecoding(unittest.TestCase):
    def test_negative_value(self) -> None:
        reading = decode_frame(build_frame(1, 0, 2, 12345, flags6=0x1))
        self.assertAlmostEqual(reading.value, -12.345)

    def test_positive_dc_flag(self) -> None:
        reading = decode_frame(build_frame(1, 0, 2, 12345, flags6=0x8))
        self.assertIn("+DC", reading.flags)
        self.assertAlmostEqual(reading.value, 12.345)

    def test_flag_bytes(self) -> None:
        reading = decode_frame(build_frame(1, 0, 2, 1, flags10=0x1))
        self.assertIn("PEAK", reading.flags)

        reading = decode_frame(build_frame(1, 0, 2, 1, flags10=0x2))
        self.assertIn("MANUALE", reading.flags)

        reading = decode_frame(build_frame(1, 0, 2, 1, flags10=0x4))
        self.assertIn("REL", reading.flags)

        reading = decode_frame(build_frame(1, 0, 2, 1, flags10=0x8))
        self.assertIn("HOLD", reading.flags)

        reading = decode_frame(build_frame(1, 0, 2, 1, stored=True))
        self.assertIn("MEMORIA", reading.flags)

    def test_units_and_scales(self) -> None:
        self.assertEqual(decode_frame(build_frame(4, 0, 0, 253)).unit, "\u00b0C")
        self.assertAlmostEqual(decode_frame(build_frame(4, 0, 0, 253)).value, 25.3)

        self.assertEqual(decode_frame(build_frame(3, 0, 4, 1)).unit, "M\u03a9")

        self.assertEqual(decode_frame(build_frame(2, 0, 5, 1)).unit, "MHz")

    def test_overload(self) -> None:
        reading = decode_frame(build_frame(1, 0, 2, 40000))
        self.assertTrue(reading.overload)

        reading = decode_frame(build_frame(1, 0, 2, 39999))
        self.assertFalse(reading.overload)

    def test_rejects_bad_checksum(self) -> None:
        nibbles = build_frame(1, 0, 2, 12345)
        nibbles[13] ^= 0x1
        with self.assertRaises(DecodeError):
            decode_frame(nibbles)

    def test_rejects_unknown_combination(self) -> None:
        # funzione 0xA non esiste nella tabella
        with self.assertRaises(DecodeError):
            decode_frame(build_frame(0xA, 0, 0, 100))

    def test_rejects_wrong_length(self) -> None:
        with self.assertRaises(DecodeError):
            decode_frame([0] * 13)


class TestFrameParser(unittest.TestCase):
    def test_reassembles_single_frame(self) -> None:
        nibbles = nibbles_from_hex(REAL_FRAMES[0][0])
        parser = FrameParser()
        frames = list(parser.feed(to_wire(nibbles)))

        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0], nibbles)
        self.assertEqual(parser.bytes_received, 14)

    def test_reassembles_split_across_chunks(self) -> None:
        wire = b"".join(to_wire(nibbles_from_hex(hex_frame)) for hex_frame, _ in REAL_FRAMES)
        parser = FrameParser()

        recovered = []
        for cut in range(0, len(wire), 5):
            recovered.extend(parser.feed(wire[cut : cut + 5]))

        self.assertEqual(len(recovered), len(REAL_FRAMES))
        for frame, (hex_frame, _) in zip(recovered, REAL_FRAMES):
            self.assertEqual(frame, nibbles_from_hex(hex_frame))

    def test_resyncs_after_garbage(self) -> None:
        wire = b"\x00\xff\x7a" + to_wire(nibbles_from_hex(REAL_FRAMES[0][0]))
        parser = FrameParser()

        frames = list(parser.feed(wire))

        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0], nibbles_from_hex(REAL_FRAMES[0][0]))
        self.assertGreater(parser.resyncs, 0)

    def test_recovers_after_dropped_byte(self) -> None:
        good = to_wire(nibbles_from_hex(REAL_FRAMES[1][0]))
        # Manca il byte in posizione 5: il frame va scartato...
        broken = good[:5] + good[6:]
        parser = FrameParser()
        frames = list(parser.feed(broken + good))

        # ...ma il frame successivo deve essere recuperato integro.
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0], nibbles_from_hex(REAL_FRAMES[1][0]))


if __name__ == "__main__":
    unittest.main()
