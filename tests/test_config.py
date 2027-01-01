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


class TestSources(unittest.TestCase):
    def test_defaults_without_sources(self) -> None:
        config = AppConfig.from_dict(full_config())

        self.assertEqual(config.sources.active, "serial")
        self.assertTrue(config.sources.serial.enabled)
        self.assertFalse(config.sources.camera.enabled)
        self.assertAlmostEqual(config.sources.camera.min_confidence, 0.55)
        # Senza punto decimale il numero puo' essere cento volte il vero.
        self.assertTrue(config.sources.camera.require_dot)
        # Correzioni immagine neutre di default.
        self.assertEqual(config.sources.camera.brightness, 0)
        self.assertAlmostEqual(config.sources.camera.contrast, 1.0)
        self.assertAlmostEqual(config.sources.camera.gamma, 1.0)
        self.assertFalse(config.sources.camera.auto_levels)

    def test_camera_image_adjustments(self) -> None:
        config = AppConfig.from_dict(
            full_config(
                sources={
                    "camera": {
                        "brightness": 25,
                        "contrast": 1.4,
                        "gamma": 0.8,
                        "auto_levels": True,
                    }
                }
            )
        )
        camera = config.sources.camera
        self.assertEqual(camera.brightness, 25)
        self.assertAlmostEqual(camera.contrast, 1.4)
        self.assertAlmostEqual(camera.gamma, 0.8)
        self.assertTrue(camera.auto_levels)

    def test_camera_image_adjustments_are_validated(self) -> None:
        cases = {
            "luminosita": {"brightness": 200},
            "contrasto": {"contrast": 4},
            "gamma": {"gamma": 0},
            "auto-livelli": {"auto_levels": "forse"},
        }
        for label, payload in cases.items():
            with self.subTest(label):
                with self.assertRaises(ConfigError):
                    AppConfig.from_dict(full_config(sources={"camera": payload}))

    def test_serial_port_can_be_selected(self) -> None:
        config = AppConfig.from_dict(
            full_config(sources={"serial": {"enabled": True, "port": "COM5"}})
        )
        self.assertEqual(config.sources.serial.port, "COM5")
        self.assertEqual(config.sources.serial.to_dict()["port"], "COM5")
        roundtrip = AppConfig.from_dict(config.to_dict())
        self.assertEqual(roundtrip.sources.serial.port, "COM5")

    def test_serial_port_is_validated(self) -> None:
        with self.assertRaises(ConfigError):
            AppConfig.from_dict(
                full_config(sources={"serial": {"port": "x" * 80}})
            )

    def test_camera_dot_check_can_be_disabled(self) -> None:
        config = AppConfig.from_dict(
            full_config(sources={"camera": {"require_dot": False}})
        )
        self.assertFalse(config.sources.camera.require_dot)

    def test_camera_hardware_controls(self) -> None:
        config = AppConfig.from_dict(
            full_config(
                sources={
                    "camera": {
                        "hardware": {
                            "brightness": 128,
                            "contrast": 32,
                            "gain": 10,
                            "exposure": 300,
                            "auto_exposure": False,
                        }
                    }
                }
            )
        )
        hardware = config.sources.camera.hardware
        self.assertEqual(hardware.brightness, 128)
        self.assertEqual(hardware.contrast, 32)
        self.assertEqual(hardware.gain, 10)
        self.assertEqual(hardware.exposure, 300)
        self.assertFalse(hardware.auto_exposure)

    def test_camera_hardware_defaults_to_untouched(self) -> None:
        hardware = AppConfig.from_dict(full_config()).sources.camera.hardware
        self.assertIsNone(hardware.brightness)
        self.assertIsNone(hardware.exposure)
        self.assertIsNone(hardware.auto_exposure)

    def test_empty_auto_exposure_means_untouched(self) -> None:
        hardware = AppConfig.from_dict(
            full_config(sources={"camera": {"hardware": {"auto_exposure": ""}}})
        ).sources.camera.hardware
        self.assertIsNone(hardware.auto_exposure)

    def test_camera_hardware_is_validated(self) -> None:
        cases = {
            "non un oggetto": "x",
            "luminosita": {"brightness": "tanto"},
            "fuori range": {"exposure": 5_000_000},
            "auto non booleana": {"auto_exposure": "forse"},
        }
        for label, payload in cases.items():
            with self.subTest(label):
                with self.assertRaises(ConfigError):
                    AppConfig.from_dict(
                        full_config(sources={"camera": {"hardware": payload}})
                    )

    def test_full_camera_block(self) -> None:
        config = AppConfig.from_dict(
            full_config(
                sources={
                    "active": "camera",
                    "serial": {"enabled": False},
                    "camera": {
                        "enabled": True,
                        "backend": "ffmpeg",
                        "device": "/dev/video2",
                        "width": 1280,
                        "height": 720,
                        "fps": 8,
                        "roi": {"x": 0.1, "y": 0.2, "w": 0.5, "h": 0.3},
                        "threshold": 120,
                        "invert": "light",
                        "min_confidence": 0.7,
                        "unit": "mA DC",
                    },
                }
            )
        )

        camera = config.sources.camera
        self.assertEqual(config.sources.active, "camera")
        self.assertFalse(config.sources.serial.enabled)
        self.assertTrue(camera.enabled)
        self.assertEqual(camera.backend, "ffmpeg")
        self.assertEqual(camera.device, "/dev/video2")
        self.assertEqual((camera.width, camera.height), (1280, 720))
        self.assertAlmostEqual(camera.fps, 8.0)
        self.assertEqual(camera.roi.as_tuple(), (0.1, 0.2, 0.5, 0.3))
        self.assertEqual(camera.threshold, 120)
        self.assertEqual(camera.invert, "light")
        self.assertEqual(camera.unit, "mA DC")

    def test_enabled_accepts_strings(self) -> None:
        config = AppConfig.from_dict(
            full_config(sources={"serial": {"enabled": "false"}, "camera": {"enabled": "true"}})
        )
        self.assertFalse(config.sources.serial.enabled)
        self.assertTrue(config.sources.camera.enabled)

    def test_documented_failures(self) -> None:
        cases = {
            "sorgente attiva ignota": full_config(sources={"active": "radio"}),
            "roi fuori frame": full_config(
                sources={"camera": {"roi": {"x": 0.8, "y": 0.1, "w": 0.4, "h": 0.2}}}
            ),
            "roi negativa": full_config(
                sources={"camera": {"roi": {"x": -0.1, "y": 0.1, "w": 0.2, "h": 0.2}}}
            ),
            "backend ignoto": full_config(sources={"camera": {"backend": "v4l2"}}),
            "polarita ignota": full_config(sources={"camera": {"invert": "boh"}}),
            "fps fuori range": full_config(sources={"camera": {"fps": 60}}),
            "risoluzione fuori range": full_config(sources={"camera": {"width": 4000}}),
            "affidabilita fuori range": full_config(
                sources={"camera": {"min_confidence": 2}}
            ),
            "soglia fuori range": full_config(sources={"camera": {"threshold": 300}}),
            "enabled non booleano": full_config(sources={"camera": {"enabled": "forse"}}),
            "unita troppo lunga": full_config(
                sources={"camera": {"unit": "unita' di misura troppo lunga"}}
            ),
        }
        for label, payload in cases.items():
            with self.subTest(label):
                with self.assertRaises(ConfigError):
                    AppConfig.from_dict(payload)

    def test_fusion_defaults(self) -> None:
        config = AppConfig.from_dict({})
        self.assertTrue(config.sources.fuse)
        self.assertAlmostEqual(config.sources.match_tolerance, 0.5)
        self.assertTrue(config.sources.auto_scale)

    def test_fusion_fields(self) -> None:
        config = AppConfig.from_dict(
            full_config(
                sources={"fuse": False, "match_tolerance": 0.2, "auto_scale": False}
            )
        )
        self.assertFalse(config.sources.fuse)
        self.assertAlmostEqual(config.sources.match_tolerance, 0.2)
        self.assertFalse(config.sources.auto_scale)

    def test_tolerance_out_of_range(self) -> None:
        with self.assertRaises(ConfigError):
            AppConfig.from_dict(full_config(sources={"match_tolerance": 9}))

    def test_round_trip_keeps_camera_settings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            store = ConfigStore(path)
            store.apply(
                full_config(
                    sources={
                        "active": "camera",
                        "camera": {"enabled": True, "roi": {"x": 0.05, "y": 0.1, "w": 0.4, "h": 0.2}},
                    }
                )
            )
            reloaded = ConfigStore(path).get()
            self.assertEqual(reloaded.sources.active, "camera")
            self.assertTrue(reloaded.sources.camera.enabled)
            self.assertAlmostEqual(reloaded.sources.camera.roi.y, 0.1)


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
