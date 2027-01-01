"""Test dell'invio OSC e della codifica del valore per MIDI."""

from __future__ import annotations

import socket
import struct
import time
import unittest
from pathlib import Path

from ex540.config import AppConfig, ConfigStore
from ex540.output import OutputRouter, encode_osc_message, to_midi_value


def store_with(mode: str, *, min_: float = 10.0, max_: float = 20.0,
               host: str = "127.0.0.1", port: int = 9000,
               address: str = "/ex540/level") -> ConfigStore:
    store = ConfigStore(path=None)
    store.apply(
        {
            "limits": {"min": min_, "max": max_},
            "output": {
                "mode": mode,
                "osc": {"host": host, "port": port, "address": address},
                "midi": {"port": "", "channel": 1, "control": 1},
            },
        }
    )
    return store


class TestOscEncoding(unittest.TestCase):
    def test_layout(self) -> None:
        payload = encode_osc_message("/a", 0.5)

        # indirizzo "/a" -> 2 byte + nullo + 1 di padding = 4
        self.assertEqual(payload[:4], b"/a\x00\x00")
        # type tag ",f" -> 2 byte + nullo + 1 di padding = 4
        self.assertEqual(payload[4:8], b",f\x00\x00")
        self.assertEqual(struct.unpack(">f", payload[8:12])[0], 0.5)

    def test_address_padding_follows_osc_rules(self) -> None:
        # "/a" -> 2 byte + nullo = 3, arrotondato a 4
        self.assertEqual(encode_osc_message("/a", 0.0)[:4], b"/a\x00\x00")
        # "/abc" -> 4 byte + nullo = 5, arrotondato a 8
        self.assertEqual(encode_osc_message("/abc", 0.0)[:8], b"/abc\x00\x00\x00\x00")
        # qualunque indirizzo produce un messaggio multiplo di 4
        for address in ("/", "/a", "/abc", "/ex540/level", "/x" * 10):
            self.assertEqual(len(encode_osc_message(address, 0.0)) % 4, 0)

    def test_float_precision(self) -> None:
        payload = encode_osc_message("/x", 0.6146)
        value = struct.unpack(">f", payload[-4:])[0]
        self.assertAlmostEqual(value, 0.6146, places=5)


class TestMidiValue(unittest.TestCase):
    def test_endpoints(self) -> None:
        self.assertEqual(to_midi_value(0.0), 0)
        self.assertEqual(to_midi_value(1.0), 127)

    def test_midpoint(self) -> None:
        self.assertEqual(to_midi_value(0.5), 64)

    def test_clamps_outside_range(self) -> None:
        self.assertEqual(to_midi_value(-1.0), 0)
        self.assertEqual(to_midi_value(2.0), 127)


class TestOutputConfig(unittest.TestCase):
    def test_midi_without_a_port_reports_a_warning(self) -> None:
        router = OutputRouter(store=store_with("midi"))
        self.addCleanup(router.stop)
        warning = router.apply_config()
        self.assertIsNotNone(warning)
        self.assertIn("porta MIDI", warning or "")

    def test_osc_mode_does_not_touch_the_midi_port(self) -> None:
        store = store_with("osc")
        store.get().output.midi.port = "porta inesistente"
        router = OutputRouter(store=store)
        self.addCleanup(router.stop)
        self.assertIsNone(router.apply_config())


class TestOscDelivery(unittest.TestCase):
    """Verifica end-to-end su un socket UDP vero."""

    def _listener(self) -> socket.socket:
        listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        listener.bind(("127.0.0.1", 0))
        listener.settimeout(3.0)
        self.addCleanup(listener.close)
        return listener

    def test_value_is_sent_and_normalized(self) -> None:
        listener = self._listener()
        port = listener.getsockname()[1]
        store = store_with("osc", port=port)

        router = OutputRouter(store=store)
        router.apply_config()
        router.start()
        self.addCleanup(router.stop)

        router.submit(15.0)  # (15 - 10) / (20 - 10) = 0.5

        payload, _ = listener.recvfrom(1024)
        self.assertTrue(payload.startswith(b"/ex540/level\x00"))
        self.assertEqual(struct.unpack(">f", payload[-4:])[0], 0.5)

    def test_value_above_max_saturates(self) -> None:
        listener = self._listener()
        port = listener.getsockname()[1]
        store = store_with("osc", port=port)

        router = OutputRouter(store=store)
        router.apply_config()
        router.start()
        self.addCleanup(router.stop)

        router.submit(999.0)

        payload, _ = listener.recvfrom(1024)
        self.assertEqual(struct.unpack(">f", payload[-4:])[0], 1.0)

    def test_pre_normalized_level_is_sent_as_is(self) -> None:
        """Il livello arriva gia' ammorbidito: non va rimappato una seconda volta."""
        listener = self._listener()
        port = listener.getsockname()[1]
        store = store_with("osc", port=port)  # limiti 10..20

        router = OutputRouter(store=store)
        router.apply_config()
        router.start()
        self.addCleanup(router.stop)

        router.submit(15.0, level=0.8)  # 15 varrebbe 0.5

        payload, _ = listener.recvfrom(1024)
        self.assertAlmostEqual(struct.unpack(">f", payload[-4:])[0], 0.8, places=5)

    def test_custom_address(self) -> None:
        listener = self._listener()
        port = listener.getsockname()[1]
        store = store_with("osc", port=port, address="/luci/dimmer")

        router = OutputRouter(store=store)
        router.apply_config()
        router.start()
        self.addCleanup(router.stop)

        router.submit(12.0)

        payload, _ = listener.recvfrom(1024)
        self.assertTrue(payload.startswith(b"/luci/dimmer\x00"))

    def test_nothing_is_sent_when_off(self) -> None:
        listener = self._listener()
        port = listener.getsockname()[1]
        store = store_with("off", port=port)

        router = OutputRouter(store=store)
        router.apply_config()
        router.start()
        self.addCleanup(router.stop)

        router.submit(15.0)

        with self.assertRaises(socket.timeout):
            listener.recvfrom(1024)

    def test_status_counts_deliveries(self) -> None:
        listener = self._listener()
        port = listener.getsockname()[1]
        store = store_with("osc", port=port)

        router = OutputRouter(store=store)
        router.apply_config()
        router.start()
        self.addCleanup(router.stop)

        router.submit(15.0)
        listener.recvfrom(1024)

        deadline = 3.0
        while router.status()["sent"] == 0 and deadline > 0:
            time.sleep(0.02)
            deadline -= 0.02

        status = router.status()
        self.assertEqual(status["sent"], 1)
        self.assertAlmostEqual(status["last_value"], 0.5)
        self.assertIsNone(status["last_error"])


if __name__ == "__main__":
    unittest.main()
