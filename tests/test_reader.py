"""Test della scoperta delle porte seriali (nessun hardware richiesto)."""

from __future__ import annotations

import unittest
from dataclasses import dataclass
from unittest import mock

from ex540.reader import Reader, find_port, list_serial_ports


@dataclass
class FakePort:
    device: str
    description: str = ""
    vid: int | None = None
    pid: int | None = None


class FindPortTest(unittest.TestCase):
    def test_explicit_port_wins(self) -> None:
        self.assertEqual(find_port("COM5"), "COM5")

    def test_cp210x_is_preferred(self) -> None:
        ports = [
            FakePort("/dev/ttyS0", "ttyS0"),
            FakePort("COM5", "CP2102 USB to UART", 0x10C4, 0xEA60),
        ]
        with mock.patch("ex540.reader.list_ports.comports", return_value=ports):
            self.assertEqual(find_port(), "COM5")

    def test_nothing_connected(self) -> None:
        with mock.patch("ex540.reader.list_ports.comports", return_value=[]):
            self.assertIsNone(find_port())


class PortChangeTest(unittest.TestCase):
    def test_same_port_does_not_trigger_a_reopen(self) -> None:
        reader = Reader(port="/dev/ttyUSB0")
        generation = reader._port_generation
        reader.set_port("/dev/ttyUSB0")
        self.assertEqual(reader._port_generation, generation)

    def test_clearing_the_port_requests_a_reopen(self) -> None:
        """Tornare all'autodetect deve far riaprire il dispositivo."""
        reader = Reader(port="/dev/ttyUSB0")
        generation = reader._port_generation
        reader.set_port("")
        self.assertIsNone(reader._port)
        self.assertGreater(reader._port_generation, generation)

    def test_active_connection_exits_when_the_port_changes(self) -> None:
        reader = Reader(port=None)
        generation = reader._port_generation

        class FakeConnection:
            def __init__(self) -> None:
                self.dtr = None
                self.rts = None
                self.reads = 0

            def reset_input_buffer(self) -> None:
                pass

            def read(self, count: int) -> bytes:
                self.reads += 1
                reader.set_port("/dev/ttyUSB1")
                return b""

        connection = FakeConnection()
        reader._serve(connection, "/dev/ttyUSB0", generation)
        self.assertEqual(connection.reads, 1)
        self.assertGreater(reader._port_generation, generation)


class ListPortsTest(unittest.TestCase):
    def test_ports_carry_description_and_ids(self) -> None:
        ports = [
            FakePort("COM5", "CP2102 USB to UART", 0x10C4, 0xEA60),
            FakePort("COM1", "Serial"),
        ]
        with mock.patch("ex540.reader.list_ports.comports", return_value=ports):
            result = list_serial_ports()

        self.assertEqual([entry["device"] for entry in result], ["COM1", "COM5"])
        self.assertFalse(result[0]["cp210x"])
        self.assertEqual(result[0]["vid"], "")
        self.assertTrue(result[1]["cp210x"])
        self.assertEqual(result[1]["vid"], "10c4")
        self.assertEqual(result[1]["pid"], "ea60")
        self.assertEqual(result[1]["description"], "CP2102 USB to UART")


if __name__ == "__main__":
    unittest.main()
