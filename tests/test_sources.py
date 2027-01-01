"""Test del coordinamento fra le due sorgenti (fusione e riserva)."""

from __future__ import annotations

import time
import unittest
from dataclasses import dataclass
from unittest import mock

from ex540.config import ConfigStore
from ex540.sources import SourceHub

STALE = 0.05  # secondi, per non aspettare nei test


@dataclass
class FakeReading:
    value: float
    unit: str = "V DC"
    decimals: int = 3
    overload: bool = False

    def to_dict(self) -> dict:
        return {
            "value": self.value,
            "unit": self.unit,
            "decimals": self.decimals,
            "overload": self.overload,
        }


class FakeReader:
    def __init__(self) -> None:
        self.enabled = True

    def snapshot(self) -> dict:
        return {"state": "live", "port": "/dev/ttyUSB0", "frames": 1}

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled

    def set_port(self, port: str | None) -> None:
        self.port = port

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


class FakeCamera:
    def __init__(self) -> None:
        self.applied = 0
        self.confirm_hook = None

    def set_confirm_hook(self, hook) -> None:
        self.confirm_hook = hook

    def snapshot(self) -> dict:
        return {"state": "live", "enabled": True, "frames": 1}

    def apply_config(self) -> None:
        self.applied += 1

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


class FakeRouter:
    def __init__(self) -> None:
        self.values: list[float] = []
        self.levels: list[float | None] = []

    def submit(self, value: float, level: float | None = None) -> None:
        self.values.append(value)
        self.levels.append(level)


def build(
    active: str = "camera",
    *,
    fallback: bool = True,
    fuse: bool = True,
    serial: bool = True,
    camera: bool = True,
    tolerance: float = 0.5,
    auto_scale: bool = True,
) -> tuple[SourceHub, FakeRouter, list, ConfigStore, FakeCamera]:
    store = ConfigStore(None)
    sources = store.get().sources
    sources.active = active
    sources.fallback = fallback
    sources.fallback_after = STALE
    sources.fuse = fuse
    sources.match_tolerance = tolerance
    sources.auto_scale = auto_scale
    sources.serial.enabled = serial
    sources.camera.enabled = camera

    router = FakeRouter()
    events: list = []
    fake_camera = FakeCamera()
    hub = SourceHub(store, FakeReader(), fake_camera, router, events.append)
    return hub, router, events, store, fake_camera


def camera_reading(value: float, decimals: int = 3) -> dict:
    return {
        "type": "reading",
        "source": "camera",
        "value": value,
        "text": f"{value}",
        "decimals": decimals,
    }


def last(events: list) -> dict:
    """Ultima lettura pubblicata (gli eventi ``sources`` non c'entrano)."""
    for event in reversed(events):
        if event.get("type") == "reading":
            return event
    raise AssertionError("nessuna lettura pubblicata")


class FusionTest(unittest.TestCase):
    def test_both_sources_are_routed(self) -> None:
        """La telecamera riempie, il riferimento corregge: passano entrambe."""
        hub, router, events, _, _ = build("camera")
        hub.on_camera(camera_reading(12.5))
        hub.on_serial(FakeReading(12.4))
        self.assertEqual(router.values, [12.5, 12.4])
        self.assertEqual(last(events)["role"], "reference")
        self.assertTrue(last(events)["used"])

    def test_reference_is_always_accepted(self) -> None:
        hub, router, _, _, _ = build("camera")
        hub.on_serial(FakeReading(14.207))
        hub.on_camera(camera_reading(14.9))  # scarto 5%: dentro la tolleranza
        self.assertEqual(router.values[0], 14.207)
        self.assertEqual(router.values[1], 14.9)

    def test_fast_reading_far_from_reference_is_rejected(self) -> None:
        """Una lettura dieci volte il riferimento e' un punto decimale perso."""
        hub, router, events, _, _ = build("camera", auto_scale=False)
        hub.on_serial(FakeReading(14.207))
        hub.on_camera(camera_reading(142.07))
        self.assertEqual(router.values, [14.207])
        self.assertFalse(last(events)["used"])
        self.assertFalse(last(events)["confirmed"])

    def test_reference_wins_between_serial_samples(self) -> None:
        """Con il riferimento fresco la lettura veloce e' marcata confirmed."""
        hub, _, events, _, _ = build("camera")
        hub.on_serial(FakeReading(14.207))
        hub.on_camera(camera_reading(14.3))
        self.assertTrue(last(events)["confirmed"])
        self.assertAlmostEqual(last(events)["delta"], 0.093, places=6)

    def test_mode_reports_the_sources_in_use(self) -> None:
        hub, _, _, _, _ = build("camera")
        self.assertEqual(hub.mode(), "none")
        hub.on_serial(FakeReading(14.207))
        self.assertEqual(hub.mode(), "serial")
        hub.on_camera(camera_reading(14.207))
        self.assertEqual(hub.mode(), "fused")

    def test_no_reference_means_everything_is_used(self) -> None:
        hub, router, events, _, _ = build("camera", serial=False)
        hub.on_camera(camera_reading(9.99))
        self.assertTrue(events[-1]["used"])
        self.assertEqual(router.values, [9.99])

    def test_overload_is_not_used(self) -> None:
        hub, router, events, _, _ = build("camera")
        hub.on_serial(FakeReading(40000.0, overload=True))
        self.assertFalse(last(events)["used"])
        self.assertEqual(router.values, [])

    def test_overload_is_not_used_as_a_reference(self) -> None:
        """Un OL della seriale non deve far scartare la telecamera."""
        hub, router, events, _, _ = build("camera")
        hub.on_serial(FakeReading(40000.0, overload=True))
        hub.on_camera(camera_reading(1.0))
        self.assertTrue(last(events)["used"])
        self.assertEqual(router.values, [1.0])

    def test_serial_stays_the_reference_even_when_selected_as_active(self) -> None:
        """Scegliere la seriale come attiva non ribalta i ruoli della fusione."""
        hub, router, events, _, _ = build("serial", auto_scale=False)
        self.assertEqual(hub.reference(), "serial")
        hub.on_serial(FakeReading(14.207))
        hub.on_camera(camera_reading(142.07))  # punto decimale perso
        # La lettura esatta della seriale non viene scartata dalla telecamera.
        self.assertEqual(router.values, [14.207])
        self.assertFalse(last(events)["used"])
        self.assertEqual(last(events)["role"], "fast")
        hub.on_serial(FakeReading(14.3))
        self.assertEqual(router.values, [14.207, 14.3])

    def test_a_disabled_serial_does_not_teach_the_decimal_correction(self) -> None:
        hub, _, _, store, _ = build("camera")
        hub.on_serial(FakeReading(14.207))
        store.get().sources.serial.enabled = False
        hub.apply_config()
        for _ in range(3):
            hub.on_camera(camera_reading(1.4207, decimals=4))
        self.assertEqual(hub.snapshot()["scale"], 1.0)


class FallbackTest(unittest.TestCase):
    def test_preferred_keeps_the_badge_while_fresh(self) -> None:
        hub, _, _, _, _ = build("camera")
        hub.on_camera(camera_reading(12.5))
        hub.on_serial(FakeReading(12.4))
        self.assertEqual(hub.effective(), "camera")

    def test_falls_back_to_reference_when_camera_goes_silent(self) -> None:
        hub, router, events, _, _ = build("camera")
        hub.on_camera(camera_reading(12.5))
        time.sleep(STALE * 1.5)

        # Nessuna lettura fresca: il badge resta sulla preferita finche' la
        # riserva non parla.
        self.assertEqual(hub.effective(), "camera")
        hub.on_serial(FakeReading(12.4))
        self.assertEqual(hub.effective(), "serial")
        self.assertEqual(router.values, [12.5, 12.4])
        self.assertTrue(any(event.get("effective") == "serial" for event in events))

    def test_disabled_primary_falls_back(self) -> None:
        hub, router, _, _, _ = build("camera", camera=False)
        hub.on_serial(FakeReading(5.0))
        self.assertEqual(router.values, [5.0])
        self.assertEqual(hub.effective(), "serial")

    def test_disabling_the_primary_discards_its_freshness(self) -> None:
        """Una lettura fresca di una sorgente appena spenta non vale piu'."""
        hub, router, _, store, _ = build("camera")
        hub.on_camera(camera_reading(12.5))
        store.get().sources.camera.enabled = False
        hub.apply_config()
        self.assertEqual(hub.effective(), "camera")
        hub.on_serial(FakeReading(12.4))
        self.assertEqual(hub.effective(), "serial")
        self.assertEqual(router.values, [12.5, 12.4])

    def test_fallback_and_fusion_off(self) -> None:
        hub, router, _, _, _ = build("camera", fallback=False, fuse=False)
        hub.on_camera(camera_reading(1.0))
        time.sleep(STALE * 1.5)
        self.assertEqual(hub.effective(), "camera")
        self.assertEqual(router.values, [1.0])

    def test_fuse_off_uses_only_the_active_source(self) -> None:
        hub, router, _, _, _ = build("camera", fuse=False, fallback=False)
        hub.on_serial(FakeReading(12.4))
        hub.on_camera(camera_reading(12.5))
        self.assertEqual(router.values, [12.5])


class LevelRampTest(unittest.TestCase):
    """Il livello normalizzato sale piano (fade-in) e scende subito."""

    def test_first_reading_is_immediate(self) -> None:
        hub, router, events, _, _ = build("camera", serial=False)
        hub.on_camera(camera_reading(10.0))
        self.assertAlmostEqual(last(events)["level"], 0.5, places=6)
        self.assertAlmostEqual(router.levels[0], 0.5, places=6)

    def test_a_jump_up_rises_gradually(self) -> None:
        hub, router, events, _, _ = build("camera", serial=False)
        hub.on_camera(camera_reading(2.0))  # livello 0.10
        self.assertAlmostEqual(last(events)["level"], 0.1, places=6)

        hub.on_camera(camera_reading(18.0))  # obiettivo 0.90, appena dopo
        self.assertLess(last(events)["level"], 0.2)
        # il valore misurato resta quello vero, senza rampa
        self.assertAlmostEqual(last(events)["value"], 18.0, places=6)

        with mock.patch("ex540.sources.LEVEL_RISE_SECONDS", 0.05):
            time.sleep(0.06)
            hub.on_camera(camera_reading(18.0))
        self.assertAlmostEqual(last(events)["level"], 0.9, places=6)
        self.assertAlmostEqual(router.levels[-1], 0.9, places=6)

    def test_a_drop_is_immediate(self) -> None:
        hub, _, events, _, _ = build("camera", serial=False)
        hub.on_camera(camera_reading(18.0))
        self.assertAlmostEqual(last(events)["level"], 0.9, places=6)
        hub.on_camera(camera_reading(2.0))
        self.assertAlmostEqual(last(events)["level"], 0.1, places=6)

    def test_changing_limits_resets_the_ramp(self) -> None:
        """Dopo un cambio di limiti il livello non riparte dalla scala vecchia."""
        hub, _, events, store, _ = build("camera", serial=False)
        hub.on_camera(camera_reading(10.0))  # 0.50 con limiti 0..20
        self.assertAlmostEqual(last(events)["level"], 0.5, places=6)

        store.get().limits.min = 0.0
        store.get().limits.max = 10.0
        hub.apply_config()
        hub.on_camera(camera_reading(10.0))
        self.assertAlmostEqual(last(events)["level"], 1.0, places=6)


class AutoScaleTest(unittest.TestCase):
    def _learn(self, hub) -> None:
        hub.on_serial(FakeReading(14.207))
        for _ in range(3):
            hub.on_camera(camera_reading(1.4207, decimals=4))

    def test_learns_a_lost_decimal_point(self) -> None:
        hub, router, events, _, _ = build("camera")
        self._learn(hub)
        self.assertEqual(hub.snapshot()["scale"], 10.0)
        # la lettura corretta rientra nella tolleranza e viene usata
        self.assertAlmostEqual(last(events)["value"], 14.207, places=6)
        self.assertAlmostEqual(last(events)["raw_value"], 1.4207, places=6)
        self.assertTrue(last(events)["used"])
        self.assertIn(14.207, [round(v, 6) for v in router.values])

    def test_removes_the_correction_when_no_longer_needed(self) -> None:
        hub, _, _, _, _ = build("camera")
        self._learn(hub)
        self.assertEqual(hub.snapshot()["scale"], 10.0)

        hub.on_serial(FakeReading(14.207))
        for _ in range(3):
            hub.on_camera(camera_reading(14.207, decimals=3))
        self.assertEqual(hub.snapshot()["scale"], 1.0)

    def test_auto_scale_can_be_disabled(self) -> None:
        hub, _, _, _, _ = build("camera", auto_scale=False)
        self._learn(hub)
        self.assertEqual(hub.snapshot()["scale"], 1.0)

    def test_disabling_auto_scale_forgets_the_learned_correction(self) -> None:
        hub, _, events, store, _ = build("camera")
        self._learn(hub)
        self.assertEqual(hub.snapshot()["scale"], 10.0)

        store.get().sources.auto_scale = False
        hub.apply_config()
        self.assertEqual(hub.snapshot()["scale"], 1.0)
        hub.on_serial(FakeReading(14.207))
        hub.on_camera(camera_reading(1.4207, decimals=4))
        self.assertFalse(last(events)["used"])

    def test_confirm_hook_uses_the_learned_scale(self) -> None:
        hub, _, _, _, camera = build("camera")
        self.assertFalse(camera.confirm_hook(1.4207))  # riferimento assente
        hub.on_serial(FakeReading(14.207))
        self.assertFalse(camera.confirm_hook(1.4207))  # ancora da imparare
        for _ in range(3):
            hub.on_camera(camera_reading(1.4207, decimals=4))
        self.assertTrue(camera.confirm_hook(1.4207))


class SnapshotTest(unittest.TestCase):
    def test_snapshot_exposes_fusion_state(self) -> None:
        hub, _, _, _, _ = build("camera")
        hub.on_camera(camera_reading(1.0))
        hub.on_serial(FakeReading(1.0))
        snapshot = hub.snapshot()
        self.assertEqual(snapshot["active"], "camera")
        self.assertEqual(snapshot["effective"], "camera")
        self.assertEqual(snapshot["reference"], "serial")
        self.assertEqual(snapshot["driver"], "serial")
        self.assertEqual(snapshot["mode"], "fused")
        self.assertEqual(sorted(snapshot["used_sources"]), ["camera", "serial"])
        self.assertTrue(snapshot["fuse"])
        self.assertEqual(snapshot["camera"]["last"]["value"], 1.0)
        self.assertIsNotNone(snapshot["serial"]["last"])

    def test_apply_config_realigns_effective(self) -> None:
        hub, _, _, store, _ = build("camera", camera=False)
        hub.on_serial(FakeReading(1.0))
        self.assertEqual(hub.effective(), "serial")

        store.get().sources.camera.enabled = True
        store.get().sources.active = "serial"
        hub.apply_config()
        self.assertEqual(hub.effective(), "serial")


if __name__ == "__main__":
    unittest.main()
