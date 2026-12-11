"""Test dell'acquisizione video, senza webcam: la sessione e' finta."""

from __future__ import annotations

import time
import unittest
from unittest import mock

from ex540.camera import STATE_LIVE, STATE_OFF, CameraCapture
from ex540.config import ConfigStore, Roi
from ex540.vision import recognize
from tests.vision_fixtures import render

FULL = (0.0, 0.0, 1.0, 1.0)


def make_camera(events: list) -> tuple[ConfigStore, CameraCapture]:
    store = ConfigStore(None)
    source = store.get().sources.camera
    source.enabled = True
    # I fotogrammi sintetici sono solo cifre: la regione e' tutto il frame.
    source.roi = Roi(0.0, 0.0, 1.0, 1.0)
    return store, CameraCapture(store, on_reading=events.append)


class StabilityTest(unittest.TestCase):
    """Il valore si pubblica solo dopo due fotogrammi identici."""

    def test_two_identical_frames(self) -> None:
        events: list = []
        store, camera = make_camera(events)
        source = store.get().sources.camera
        result = recognize(render("12.34").to_frame(), FULL)
        self.assertTrue(result.accepted)

        camera._publish_reading(result, source, time.time())
        self.assertEqual(events, [])

        camera._publish_reading(result, source, time.time())
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["value"], 12.34)
        self.assertEqual(events[0]["source"], "camera")
        self.assertEqual(events[0]["unit"], "V DC")
        self.assertEqual(events[0]["decimals"], 2)
        self.assertEqual(len(events[0]["glyphs"]), 4)

    def test_alternating_frames_are_suppressed(self) -> None:
        events: list = []
        store, camera = make_camera(events)
        source = store.get().sources.camera
        first = recognize(render("12.34").to_frame(), FULL)
        second = recognize(render("12.35").to_frame(), FULL)

        for result in (first, second, first, second):
            camera._publish_reading(result, source, time.time())
        self.assertEqual(events, [])

    def test_unit_comes_from_config(self) -> None:
        events: list = []
        store, camera = make_camera(events)
        store.get().sources.camera.unit = "mA DC"
        source = store.get().sources.camera
        result = recognize(render("5.50").to_frame(), FULL)
        camera._publish_reading(result, source, time.time())
        camera._publish_reading(result, source, time.time())
        self.assertEqual(events[0]["unit"], "mA DC")


class FakeSession:
    """Sessione che ripete sempre lo stesso fotogramma."""

    name = "fake"

    def __init__(self, frame) -> None:
        self._frame = frame
        self.closed = False

    def read(self):
        time.sleep(0.02)
        return self._frame

    def error(self):
        return None

    def close(self) -> None:
        self.closed = True


class ThreadTest(unittest.TestCase):
    def test_publishes_from_the_capture_thread(self) -> None:
        events: list = []
        store, camera = make_camera(events)
        session = FakeSession(render("13.879").to_frame())

        with mock.patch("ex540.camera.open_session", return_value=session):
            camera.start()
            try:
                deadline = time.time() + 5.0
                while not events and time.time() < deadline:
                    time.sleep(0.02)
                self.assertTrue(events, "nessuna lettura pubblicata")
                self.assertEqual(events[0]["value"], 13.879)
                self.assertEqual(camera.state, STATE_LIVE)
                self.assertEqual(camera.snapshot()["backend"], "fake")
                self.assertIsNotNone(camera.latest_frame())
            finally:
                camera.stop()

        self.assertTrue(session.closed)

    def test_disabled_camera_stays_off(self) -> None:
        events: list = []
        store, camera = make_camera(events)
        store.get().sources.camera.enabled = False

        with mock.patch("ex540.camera.open_session") as opener:
            camera.start()
            try:
                time.sleep(0.3)
            finally:
                camera.stop()

        opener.assert_not_called()
        self.assertEqual(events, [])
        self.assertEqual(camera.state, STATE_OFF)

    def test_disable_at_runtime(self) -> None:
        events: list = []
        store, camera = make_camera(events)
        session = FakeSession(render("7.00").to_frame())

        with mock.patch("ex540.camera.open_session", return_value=session):
            camera.start()
            try:
                deadline = time.time() + 5.0
                while not events and time.time() < deadline:
                    time.sleep(0.02)

                store.get().sources.camera.enabled = False
                camera.apply_config()

                deadline = time.time() + 3.0
                while camera.state != STATE_OFF and time.time() < deadline:
                    time.sleep(0.02)
                self.assertEqual(camera.state, STATE_OFF)
            finally:
                camera.stop()

        self.assertTrue(session.closed)


if __name__ == "__main__":
    unittest.main()
