"""Test dell'acquisizione video, senza webcam: la sessione e' finta."""

from __future__ import annotations

import sys
import time
import unittest
from unittest import mock

import ex540.camera as camera_module
from ex540.camera import (
    STATE_LIVE,
    STATE_OFF,
    STATE_REJECTING,
    STATE_WAITING,
    CameraCapture,
    OpenCvSession,
    VideoError,
    open_session,
)
from ex540.config import ConfigStore, Roi
from ex540.vision import Frame, recognize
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


class RequireDotTest(unittest.TestCase):
    """Senza punto decimale la lettura non esce: sarebbe 10 o 100 volte il vero."""

    def test_readings_without_the_dot_are_not_published(self) -> None:
        events: list = []
        store, camera = make_camera(events)
        self.assertTrue(store.get().sources.camera.require_dot)
        session = FakeSession(render("1234").to_frame())

        with mock.patch("ex540.camera.open_session", return_value=session):
            camera.start()
            try:
                time.sleep(0.5)
                state = camera.state
            finally:
                camera.stop()

        self.assertEqual(events, [])
        self.assertEqual(state, STATE_WAITING)

    def test_the_check_can_be_turned_off(self) -> None:
        events: list = []
        store, camera = make_camera(events)
        store.get().sources.camera.require_dot = False
        session = FakeSession(render("1234").to_frame())

        with mock.patch("ex540.camera.open_session", return_value=session):
            camera.start()
            try:
                deadline = time.time() + 5.0
                while not events and time.time() < deadline:
                    time.sleep(0.02)
            finally:
                camera.stop()

        self.assertTrue(events)
        self.assertEqual(events[0]["value"], 1234.0)

    def test_rejected_readings_get_a_dedicated_state(self) -> None:
        """Fotogrammi in arrivo ma letture scartate non sono \"nessun input\"."""
        events: list = []
        store, camera = make_camera(events)
        session = FakeSession(render("1234").to_frame())  # senza punto

        with mock.patch("ex540.camera.open_session", return_value=session), \
             mock.patch("ex540.camera.STALE_AFTER", 0.1):
            camera.start()
            try:
                deadline = time.time() + 5.0
                while camera.state != STATE_REJECTING and time.time() < deadline:
                    time.sleep(0.02)
                state = camera.state
            finally:
                camera.stop()

        self.assertEqual(state, STATE_REJECTING)
        self.assertEqual(events, [])
        reason = camera.snapshot()["reading"]["reason"]
        self.assertIn("punto", reason or "")


class AdjustmentTest(unittest.TestCase):
    """Le correzioni immagine valgono anche per l'anteprima, non solo per la lettura."""

    def test_preview_shows_the_adjusted_frame(self) -> None:
        events: list = []
        store, camera = make_camera(events)
        store.get().sources.camera.brightness = 40
        frame = Frame(24, 16, bytes([100]) * (24 * 16))
        session = FakeSession(frame)

        with mock.patch("ex540.camera.open_session", return_value=session):
            camera.start()
            try:
                deadline = time.time() + 5.0
                preview = None
                while time.time() < deadline:
                    preview = camera.latest_frame()
                    if preview is not None:
                        break
                    time.sleep(0.02)
            finally:
                camera.stop()

        self.assertIsNotNone(preview)
        self.assertEqual(preview.gray[0], 140)


class FakeCv2:
    """Costanti di OpenCV usate dai controlli hardware."""

    CAP_PROP_BRIGHTNESS = 10
    CAP_PROP_CONTRAST = 11
    CAP_PROP_GAIN = 14
    CAP_PROP_EXPOSURE = 15
    CAP_PROP_AUTO_EXPOSURE = 21


class RecordingCapture:
    def __init__(self, accepted: bool = True) -> None:
        self.calls: list[tuple[int, float]] = []
        self.accepted = accepted

    def set(self, prop, value) -> bool:
        self.calls.append((prop, float(value)))
        return self.accepted


class HardwareTest(unittest.TestCase):
    """Controlli hardware (solo backend OpenCV): si tocca solo cio' che e' chiesto."""

    def _session(self, store, capture=None) -> OpenCvSession:
        session = OpenCvSession(store.get().sources.camera)
        session._cv2 = FakeCv2
        session._capture = capture or RecordingCapture()
        return session

    def test_only_the_requested_controls_are_set(self) -> None:
        store = ConfigStore(None)
        camera = store.get().sources.camera
        camera.hardware.brightness = 120
        camera.hardware.contrast = 40
        session = self._session(store)

        session._apply_hardware()

        self.assertEqual(
            session._capture.calls,
            [(FakeCv2.CAP_PROP_BRIGHTNESS, 120.0), (FakeCv2.CAP_PROP_CONTRAST, 40.0)],
        )
        self.assertEqual(set(session.hardware), {"brightness", "contrast"})
        self.assertTrue(all(session.hardware.values()))

    def test_setting_exposure_switches_to_manual(self) -> None:
        store = ConfigStore(None)
        store.get().sources.camera.hardware.exposure = 300
        with mock.patch("ex540.camera.sys.platform", "linux"):
            session = self._session(store)
            session._apply_hardware()

        self.assertEqual(session._capture.calls[0], (FakeCv2.CAP_PROP_AUTO_EXPOSURE, 1.0))
        self.assertEqual(session._capture.calls[1], (FakeCv2.CAP_PROP_EXPOSURE, 300.0))

    def test_auto_exposure_can_be_explicit(self) -> None:
        store = ConfigStore(None)
        store.get().sources.camera.hardware.auto_exposure = True
        with mock.patch("ex540.camera.sys.platform", "linux"):
            session = self._session(store)
            session._apply_hardware()

        self.assertEqual(session._capture.calls, [(FakeCv2.CAP_PROP_AUTO_EXPOSURE, 3.0)])

    def test_rejected_controls_are_reported(self) -> None:
        store = ConfigStore(None)
        store.get().sources.camera.hardware.gain = 10
        session = self._session(store, RecordingCapture(accepted=False))

        session._apply_hardware()

        self.assertEqual(session.hardware, {"gain": False})

    def test_changing_hardware_reopens_the_camera(self) -> None:
        store, _ = make_camera([])
        source = store.get().sources.camera
        before = CameraCapture._capture_fingerprint(source)
        source.hardware.gain = 42
        self.assertNotEqual(before, CameraCapture._capture_fingerprint(source))


class BackendFallbackTest(unittest.TestCase):
    """Un config portato da un'altra macchina non deve rompere la telecamera."""

    def test_preferred_backend_falls_back_when_missing(self) -> None:
        store = ConfigStore(None)
        source = store.get().sources.camera
        source.backend = "ffmpeg"
        with mock.patch("ex540.camera.FfmpegSession.available", return_value=False), \
             mock.patch("ex540.camera.OpenCvSession.available", return_value=True), \
             mock.patch("ex540.camera.OpenCvSession.open", return_value="opencv"):
            self.assertEqual(open_session(source), "opencv")

    def test_opencv_preferred_falls_back_to_ffmpeg(self) -> None:
        store = ConfigStore(None)
        source = store.get().sources.camera
        source.backend = "opencv"
        with mock.patch("ex540.camera.OpenCvSession.available", return_value=False), \
             mock.patch("ex540.camera.FfmpegSession.available", return_value=True), \
             mock.patch("ex540.camera.FfmpegSession.open", return_value="ffmpeg"):
            self.assertEqual(open_session(source), "ffmpeg")

    def test_no_backend_available(self) -> None:
        store = ConfigStore(None)
        source = store.get().sources.camera
        source.backend = "auto"
        with mock.patch("ex540.camera.OpenCvSession.available", return_value=False), \
             mock.patch("ex540.camera.FfmpegSession.available", return_value=False):
            with self.assertRaises(VideoError):
                open_session(source)


class FakeWindowsCapture:
    def __init__(self, target, working) -> None:
        self.target = target
        self.working = working

    def isOpened(self) -> bool:  # noqa: N802 - nome OpenCV
        return self.target in self.working

    def release(self) -> None:
        pass

    def set(self, prop, value) -> bool:
        return True


class FakeWindowsCv2:
    CAP_PROP_FRAME_WIDTH = 3
    CAP_PROP_FRAME_HEIGHT = 4
    CAP_PROP_FPS = 5
    CAP_PROP_BUFFERSIZE = 38
    CAP_PROP_BRIGHTNESS = 10
    CAP_PROP_CONTRAST = 11
    CAP_PROP_GAIN = 14
    CAP_PROP_EXPOSURE = 15
    CAP_PROP_AUTO_EXPOSURE = 21

    def __init__(self, working) -> None:
        self.working = working
        self.requests: list = []

    def VideoCapture(self, target):  # noqa: N802 - nome OpenCV
        self.requests.append(target)
        return FakeWindowsCapture(target, self.working)


class WindowsCameraTest(unittest.TestCase):
    """Su Windows le webcam non sono file: si provano gli indici OpenCV."""

    def setUp(self) -> None:
        camera_module._windows_camera_cache = None
        self.addCleanup(setattr, camera_module, "_windows_camera_cache", None)

    def test_list_devices_probes_indices(self) -> None:
        fake = FakeWindowsCv2(working={1})
        with mock.patch("ex540.camera.sys.platform", "win32"), \
             mock.patch.dict(sys.modules, {"cv2": fake}):
            devices = camera_module.list_devices()

        self.assertEqual([device["id"] for device in devices], ["1"])
        self.assertEqual(fake.requests, [0, 1, 2, 3])

    def test_open_probes_until_a_camera_answers(self) -> None:
        store = ConfigStore(None)
        source = store.get().sources.camera
        source.device = ""
        fake = FakeWindowsCv2(working={2})
        with mock.patch("ex540.camera.sys.platform", "win32"), \
             mock.patch.dict(sys.modules, {"cv2": fake}):
            session = OpenCvSession(source).open()

        self.assertEqual(fake.requests, [0, 1, 2])
        self.assertEqual(session._capture.target, 2)

    def test_linux_device_path_is_ignored_on_windows(self) -> None:
        store = ConfigStore(None)
        source = store.get().sources.camera
        source.device = "/dev/video7"
        fake = FakeWindowsCv2(working={1})
        with mock.patch("ex540.camera.sys.platform", "win32"), \
             mock.patch.dict(sys.modules, {"cv2": fake}):
            OpenCvSession(source).open()

        self.assertEqual(fake.requests, [0, 1])

    def test_explicit_index_is_used(self) -> None:
        store = ConfigStore(None)
        source = store.get().sources.camera
        source.device = "3"
        fake = FakeWindowsCv2(working={3})
        with mock.patch("ex540.camera.sys.platform", "win32"), \
             mock.patch.dict(sys.modules, {"cv2": fake}):
            session = OpenCvSession(source).open()

        self.assertEqual(fake.requests, [3])
        self.assertEqual(session._capture.target, 3)


if __name__ == "__main__":
    unittest.main()
