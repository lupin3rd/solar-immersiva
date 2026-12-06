"""Test della configurazione e della normalizzazione."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ex540.config import AppConfig, ConfigError, ConfigStore, Limits


def full_config(**overrides) -> dict:
    config = {
        "limits": {"min": 10, "max": 20},
        "output": {
            "mode": "osc",
            "osc": {"host": "192.168.1.50", "port": 9000, "address": "/ex540/level"},
            "midi": {"port": "", "channel": 1, "control": 1},
        },
    }
    for key, value in overrides.items():
        config[key] = value
    return config


class TestParsing(unittest.TestCase):
    def test_valid_config(self) -> None:
        config = AppConfig.from_dict(full_config())

        self.assertEqual(config.limits.min, 10.0)
        self.assertEqual(config.limits.max, 20.0)
        self.assertEqual(config.output.mode, "osc")
        self.assertEqual(config.output.osc.host, "192.168.1.50")
        self.assertEqual(config.output.osc.port, 9000)
        self.assertEqual(config.output.osc.address, "/ex540/level")

    def test_defaults_for_missing_sections(self) -> None:
        config = AppConfig.from_dict({})

        self.assertEqual(config.limits.max, 20.0)
        self.assertEqual(config.output.mode, "off")

    def test_numbers_given_as_strings(self) -> None:
        config = AppConfig.from_dict(full_config(limits={"min": "10", "max": "20"}))
        self.assertEqual(config.limits.min, 10.0)

    def test_documented_failures(self) -> None:
        cases = {
            "max <= min": full_config(limits={"min": 20, "max": 10}),
            "max == min": full_config(limits={"min": 5, "max": 5}),
            "non numerico": full_config(limits={"min": "abc", "max": 10}),
            "mode ignoto": full_config(output={"mode": "dmx"}),
            "indirizzo senza slash": full_config(
                output={"mode": "osc", "osc": {"host": "1.2.3.4", "port": 9000, "address": "x"}}
            ),
            "porta fuori range": full_config(
                output={"mode": "osc", "osc": {"host": "1.2.3.4", "port": 70000, "address": "/a"}}
            ),
            "host vuoto": full_config(
                output={"mode": "osc", "osc": {"host": "", "port": 9000, "address": "/a"}}
            ),
            "canale 17": full_config(
                output={"mode": "midi", "midi": {"port": "", "channel": 17, "control": 1}}
            ),
            "cc 200": full_config(
                output={"mode": "midi", "midi": {"port": "", "channel": 1, "control": 200}}
            ),
        }
        for label, payload in cases.items():
            with self.subTest(label):
                with self.assertRaises(ConfigError):
                    AppConfig.from_dict(payload)


class TestNormalize(unittest.TestCase):
    def test_maps_limits_to_unit_interval(self) -> None:
        limits = Limits(min=10, max=20)

        self.assertAlmostEqual(limits.normalize(10), 0.0)
        self.assertAlmostEqual(limits.normalize(15), 0.5)
        self.assertAlmostEqual(limits.normalize(20), 1.0)

    def test_saturates_outside_the_limits(self) -> None:
        limits = Limits(min=10, max=20)

        self.assertAlmostEqual(limits.normalize(5), 0.0)
        self.assertAlmostEqual(limits.normalize(25), 1.0)

    def test_negative_limits(self) -> None:
        limits = Limits(min=-5, max=5)

        self.assertAlmostEqual(limits.normalize(0), 0.5)
        self.assertAlmostEqual(limits.normalize(-5), 0.0)


class TestStore(unittest.TestCase):
    def test_round_trip_through_a_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            store = ConfigStore(path)
            store.apply(full_config())

            reloaded = ConfigStore(path)
            self.assertEqual(reloaded.get().output.osc.host, "192.168.1.50")
            self.assertEqual(reloaded.get().limits.max, 20.0)

    def test_corrupt_file_falls_back_to_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text("{ questo non e' json", encoding="utf-8")

            store = ConfigStore(path)

            self.assertEqual(store.get().output.mode, "off")
            self.assertEqual(store.get().limits.max, 20.0)

    def test_invalid_file_content_falls_back_to_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"limits": {"min": 20, "max": 10}}), encoding="utf-8")

            store = ConfigStore(path)

            self.assertEqual(store.get().limits.min, 0.0)

    def test_apply_does_not_persist_invalid_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            store = ConfigStore(path)
            store.apply(full_config())

            with self.assertRaises(ConfigError):
                store.apply(full_config(limits={"min": 20, "max": 10}))

            # la configurazione valida precedente resta in vigore
            self.assertEqual(store.get().limits.min, 10.0)


if __name__ == "__main__":
    unittest.main()
