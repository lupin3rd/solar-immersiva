"""Test degli override da riga di comando."""

from __future__ import annotations

import unittest

from ex540.__main__ import apply_cli_overrides, parse_args
from ex540.config import ConfigStore


class CliOverrideTest(unittest.TestCase):
    def test_serial_and_camera_overrides_are_applied_in_memory(self) -> None:
        store = ConfigStore(None)
        store.get().sources.serial.port = "/dev/ttyUSB0"
        args = parse_args(["--serial", "/dev/ttyUSB1", "--camera", "/dev/video4"])

        apply_cli_overrides(store, args)

        sources = store.get().sources
        self.assertEqual(sources.serial.port, "/dev/ttyUSB1")
        self.assertEqual(sources.camera.device, "/dev/video4")

    def test_no_overrides_leave_the_config_unchanged(self) -> None:
        store = ConfigStore(None)
        store.get().sources.serial.port = "COM5"
        store.get().sources.camera.device = "1"
        args = parse_args([])

        apply_cli_overrides(store, args)

        sources = store.get().sources
        self.assertEqual(sources.serial.port, "COM5")
        self.assertEqual(sources.camera.device, "1")


if __name__ == "__main__":
    unittest.main()
