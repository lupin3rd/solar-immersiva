"""Acquisizione dalla webcam e riconoscimento del display, in un thread.

La webcam e' la seconda sorgente di misura: legge lo stesso valore che il
multimetro mostra a display, senza passare per il ricevitore RF. Le due strade
sono indipendenti e si possono accendere e spegnere separatamente dalla GUI.

Due backend, scelti a runtime:

* **opencv** (``cv2``) se installato: funziona su Linux e Windows;
* **ffmpeg** altrimenti: nessuna dipendenza Python, ma serve il binario.

Entrambi consegnano :class:`ex540.vision.Frame` in scala di grigi, cosi' il
riconoscimento non sa nulla di come il fotogramma e' arrivato.
"""

from __future__ import annotations

import glob
import importlib.util
import logging
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

from .config import CameraSource, ConfigStore
from .vision import Frame, Recognition, adjust_frame, adjustment_lut, recognize

log = logging.getLogger(__name__)

#: Stati esposti alla UI.
STATE_OFF = "off"
STATE_WAITING = "waiting"
STATE_LIVE = "live"
#: La telecamera produce fotogrammi ma nessuna lettura viene accettata: il
#: display si vede ma il riconoscimento scarta tutto (per esempio manca il
#: punto decimale o l'affidabilita' e' bassa).
STATE_REJECTING = "rejecting"
STATE_ERROR = "error"

#: Attese dopo un errore di apertura o un flusso interrotto.
RETRY_DELAY = 3.0

#: Dopo quanti secondi senza letture valide lo stato diventa "rejecting".
STALE_AFTER = 2.0

#: Quante letture consecutive identiche servono prima di pubblicare il valore
#: (sopprime il lampeggio di una cifra letta male su un singolo fotogramma).
STABLE_FRAMES = 2


class VideoError(RuntimeError):
    """Problema di acquisizione, con messaggio gia' pronto per l'utente."""


def default_device() -> str:
    """Dispositivo usato quando la configurazione non ne indica uno."""
    if sys.platform == "win32":
        return ""  # DirectShow vuole il nome della webcam, non un indice
    return "/dev/video0"


def list_devices() -> list[dict]:
    """Webcam visibili: file di dispositivo su Linux, indici su Windows."""
    if sys.platform == "win32":
        return _windows_cameras()

    devices: list[dict] = []
    for path in sorted(glob.glob("/dev/video*")):
        base = Path("/sys/class/video4linux") / Path(path).name
        try:
            index = int((base / "index").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            index = 0
        if index != 0:
            # I nodi con index 1 sono di metadati, non di cattura.
            continue
        name = ""
        try:
            name = (base / "name").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            pass
        devices.append({"id": path, "name": name})
    return devices


_windows_camera_cache: tuple[float, list[dict]] | None = None


def _windows_cameras(limit: int = 4, ttl: float = 5.0) -> list[dict]:
    """Webcam apribili su Windows, provando gli indici 0..limit-1.

    Windows non espone le webcam come file e OpenCV non sa elencarle per nome:
    si prova ad aprire ogni indice e si tengono quelli che rispondono. Il
    risultato resta in cache per qualche secondo, perche' l'endpoint viene
    chiamato quando si aprono le impostazioni della telecamera.
    """
    global _windows_camera_cache
    now = time.monotonic()
    if _windows_camera_cache is not None and now - _windows_camera_cache[0] < ttl:
        return _windows_camera_cache[1]

    devices: list[dict] = []
    try:
        import cv2
    except Exception:
        return []
    for index in range(limit):
        capture = cv2.VideoCapture(index)
        try:
            if capture.isOpened():
                devices.append({"id": str(index), "name": f"webcam {index}"})
        finally:
            capture.release()
    _windows_camera_cache = (now, devices)
    return devices


# ------------------------------------------------------------------- sessioni


def _read_exact(stream, count: int) -> bytes | None:
    """Legge esattamente ``count`` byte, o ``None`` se il flusso finisce."""
    chunks: list[bytes] = []
    remaining = count
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class FfmpegSession:
    """``ffmpeg`` che scrive fotogrammi grigi grezzi su stdout."""

    name = "ffmpeg"

    @staticmethod
    def available() -> bool:
        return shutil.which("ffmpeg") is not None

    def __init__(self, source: CameraSource) -> None:
        self._source = source
        self._process: subprocess.Popen | None = None
        self._drain: threading.Thread | None = None
        self._stderr: deque[str] = deque(maxlen=30)

    def open(self) -> "FfmpegSession":
        source = self._source
        device = source.device or default_device()
        size = f"{source.width}x{source.height}"
        framerate = f"{source.fps:g}"

        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"]
        if sys.platform == "win32":
            if not device:
                raise VideoError(
                    "indica il nome della webcam (Gestione dispositivi, "
                    "es. 'USB2.0 UVC PC Camera')"
                )
            command += ["-f", "dshow", "-framerate", framerate, "-video_size", size, "-i", device]
        else:
            command += ["-f", "v4l2", "-framerate", framerate, "-video_size", size, "-i", device]
        command += [
            "-an", "-sn",
            "-vf", f"scale={source.width}:{source.height}",
            "-pix_fmt", "gray",
            "-f", "rawvideo", "-",
        ]

        log.debug("avvio %s", " ".join(command))
        self._process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self._drain = threading.Thread(
            target=self._drain_stderr, name="ex540-ffmpeg", daemon=True
        )
        self._drain.start()
        return self

    def _drain_stderr(self) -> None:
        assert self._process is not None and self._process.stderr is not None
        for line in self._process.stderr:
            text = line.decode("utf-8", "replace").strip()
            if text:
                self._stderr.append(text)
                log.debug("ffmpeg: %s", text)

    def read(self) -> Frame | None:
        if self._process is None or self._process.stdout is None:
            return None
        expected = self._source.width * self._source.height
        data = _read_exact(self._process.stdout, expected)
        if data is None:
            return None
        return Frame(self._source.width, self._source.height, data)

    def error(self) -> str | None:
        return self._stderr[-1] if self._stderr else None

    def close(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        try:
            process.terminate()
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            process.kill()
        except OSError:
            pass
        for stream in (process.stdout, process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass


class OpenCvSession:
    """``cv2.VideoCapture``: funziona anche su Windows senza ffmpeg."""

    name = "opencv"

    @staticmethod
    def available() -> bool:
        return importlib.util.find_spec("cv2") is not None

    def __init__(self, source: CameraSource) -> None:
        self._source = source
        self._cv2 = None
        self._capture = None
        #: Esito dei controlli hardware: nome -> True se il driver l'ha preso.
        self.hardware: dict[str, bool] = {}

    def open(self) -> "OpenCvSession":
        import cv2

        source = self._source
        device = source.device or default_device()
        if sys.platform == "win32" and device.startswith("/dev/"):
            # Config copiato da Linux: non e' un nome DirectShow valido.
            device = ""
        if not device:
            targets: list[int | str] = list(range(4)) if sys.platform == "win32" else [0]
        elif device.isdigit():
            targets = [int(device)]
        else:
            targets = [device]

        capture = None
        for target in targets:
            candidate = cv2.VideoCapture(target)
            if candidate.isOpened():
                capture = candidate
                break
            candidate.release()
        if capture is None:
            raise VideoError(f"impossibile aprire la webcam '{device or 0}'")
        capture.set(cv2.CAP_PROP_FRAME_WIDTH, source.width)
        capture.set(cv2.CAP_PROP_FRAME_HEIGHT, source.height)
        capture.set(cv2.CAP_PROP_FPS, source.fps)
        capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)

        self._cv2 = cv2
        self._capture = capture
        self._apply_hardware()
        return self

    @staticmethod
    def _auto_exposure_value(enabled: bool) -> float:
        """Valore di CAP_PROP_AUTO_EXPOSURE per il backend in uso.

        Non e' lo stesso ovunque: V4L2 usa un menu (1 = manuale, 3 = automatico),
        DirectShow usa 0.25 / 0.75.
        """
        if sys.platform == "win32":
            return 0.75 if enabled else 0.25
        return 3.0 if enabled else 1.0

    def _apply_hardware(self) -> None:
        """Imposta i controlli hardware richiesti; il driver puo' rifiutarli.

        L'esito finisce in :attr:`hardware`, cosi' la GUI puo' dire quali
        valori la webcam ha accettato davvero.
        """
        cv2 = self._cv2
        capture = self._capture
        wanted = self._source.hardware
        if cv2 is None or capture is None or wanted is None:
            return

        if wanted.auto_exposure is not None:
            self.hardware["auto_exposure"] = bool(
                capture.set(
                    cv2.CAP_PROP_AUTO_EXPOSURE,
                    self._auto_exposure_value(wanted.auto_exposure),
                )
            )
        elif wanted.exposure is not None:
            # Con l'esposizione automatica attiva il valore verrebbe ignorato:
            # si passa in manuale, a meno che l'utente non abbia scelto altro.
            self.hardware["auto_exposure"] = bool(
                capture.set(
                    cv2.CAP_PROP_AUTO_EXPOSURE, self._auto_exposure_value(False)
                )
            )

        controls = (
            ("brightness", cv2.CAP_PROP_BRIGHTNESS, wanted.brightness),
            ("contrast", cv2.CAP_PROP_CONTRAST, wanted.contrast),
            ("gain", cv2.CAP_PROP_GAIN, wanted.gain),
            ("exposure", cv2.CAP_PROP_EXPOSURE, wanted.exposure),
        )
        for name, prop, value in controls:
            if value is None:
                continue
            self.hardware[name] = bool(capture.set(prop, float(value)))

    def read(self) -> Frame | None:
        if self._capture is None or self._cv2 is None:
            return None
        ok, frame = self._capture.read()
        if not ok or frame is None:
            return None
        gray = self._cv2.cvtColor(frame, self._cv2.COLOR_BGR2GRAY)
        height, width = gray.shape[:2]
        return Frame(width, height, gray.tobytes())

    def error(self) -> str | None:
        return None

    def close(self) -> None:
        capture = self._capture
        self._capture = None
        if capture is not None:
            try:
                capture.release()
            except Exception:
                pass


def open_session(source: CameraSource):
    """Apre il backend richiesto (o il primo disponibile) e restituisce la sessione.

    Se il backend preferito non e' disponibile su questa macchina si prova
    l'altro: un config portato da un altro computer (per esempio con
    ``backend: ffmpeg``) deve continuare a funzionare con il bundle che
    include opencv, e viceversa.
    """
    preference = source.backend
    if preference == "opencv" and OpenCvSession.available():
        return OpenCvSession(source).open()
    if preference == "ffmpeg" and FfmpegSession.available():
        return FfmpegSession(source).open()
    if preference != "auto":
        log.warning(
            "backend %s non disponibile su questa macchina, provo l'altro",
            preference,
        )

    if OpenCvSession.available():
        return OpenCvSession(source).open()
    if FfmpegSession.available():
        return FfmpegSession(source).open()
    raise VideoError(
        "nessun backend video: installa ffmpeg oppure opencv-python-headless"
    )


# ------------------------------------------------------------------ acquisizione


class CameraCapture:
    """Apre la webcam, riconosce il display e pubblica le letture."""

    def __init__(
        self,
        store: ConfigStore,
        on_reading: Callable[[dict], None] | None = None,
        publish: Callable[[dict], None] | None = None,
    ) -> None:
        self._store = store
        self._on_reading = on_reading
        self._publish = publish
        self._confirm: Callable[[float], bool] | None = None

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._generation = 0

        self._frame: Frame | None = None
        self._frame_at: float | None = None
        self._fingerprint: tuple | None = None

        self._backend: str | None = None
        self._device: str | None = None
        self._hardware: dict[str, bool] = {}
        self._candidate: str | None = None
        self._candidate_count = 0
        self._published: dict | None = None
        self._last: Recognition | None = None
        self._last_at: float | None = None

        self.state = STATE_OFF
        self.error: str | None = None
        self.frames = 0
        self.fps = 0.0

    # ------------------------------------------------------------ ciclo di vita

    def set_reading_hook(self, hook: Callable[[dict], None] | None) -> None:
        self._on_reading = hook

    def set_event_sink(self, sink: Callable[[dict], None] | None) -> None:
        self._publish = sink

    def set_confirm_hook(self, hook: Callable[[float], bool] | None) -> None:
        """Chi decide se una lettura e' coerente con il riferimento.

        Quando la risposta e' positiva la lettura esce subito, senza aspettare
        i due fotogrammi di stabilizzazione: e' il riferimento a garantire che
        non sia un abbaglio.
        """
        self._confirm = hook

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="ex540-camera", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=4.0)
            self._thread = None
        self.state = STATE_OFF

    @staticmethod
    def _capture_fingerprint(source: CameraSource) -> tuple:
        """Parametri che richiedono di riaprire il dispositivo.

        Regione di interesse, soglia e affidabilita' si leggono a ogni
        fotogramma, quindi trascinare il riquadro nella GUI non fa ripartire
        la webcam (e non congela l'anteprima).
        """
        return (
            source.enabled,
            source.backend,
            source.device,
            source.width,
            source.height,
            source.fps,
            source.hardware.brightness,
            source.hardware.contrast,
            source.hardware.gain,
            source.hardware.exposure,
            source.hardware.auto_exposure,
        )

    def apply_config(self) -> None:
        """Rilegge la configurazione; riapre il dispositivo solo se serve."""
        fingerprint = self._capture_fingerprint(self._store.get().sources.camera)
        with self._lock:
            changed = fingerprint != self._fingerprint
            self._fingerprint = fingerprint
            if changed:
                self._generation += 1
        self._wake.set()

    # -------------------------------------------------------------------- ciclo

    def _wait(self, seconds: float) -> None:
        self._wake.wait(seconds)
        self._wake.clear()

    def _run(self) -> None:
        while not self._stop.is_set():
            source = self._store.get().sources.camera
            if not source.enabled:
                with self._lock:
                    # Senza sorgente non si tiene in giro l'ultimo fotogramma
                    # ne' l'ultima lettura: la GUI mostrerebbe dati vecchi.
                    self._frame = None
                    self._frame_at = None
                    self._last = None
                    self._last_at = None
                    self._published = None
                    self._candidate = None
                    self._candidate_count = 0
                self._set_state(STATE_OFF)
                self._wait(0.5)
                continue

            with self._lock:
                generation = self._generation

            session = None
            try:
                session = open_session(source)
                with self._lock:
                    self._backend = session.name
                    self._device = source.device or default_device()
                    self._hardware = dict(getattr(session, "hardware", {}))
                    # Sessione nuova: si riparte dalla stabilizzazione.
                    self._frame = None
                    self._frame_at = None
                    self._last = None
                    self._last_at = None
                    self._published = None
                    self._candidate = None
                    self._candidate_count = 0
                self._set_state(STATE_WAITING)
                self._capture(session, generation)
            except VideoError as exc:
                self._set_state(STATE_ERROR, str(exc))
            except Exception as exc:  # pragma: no cover - rete di sicurezza
                log.exception("errore imprevisto nella telecamera")
                self._set_state(STATE_ERROR, f"errore video: {exc}")
            finally:
                if session is not None:
                    session.close()

            source = self._store.get().sources.camera
            if not self._stop.is_set() and self._generation == generation and source.enabled:
                self._wait(RETRY_DELAY)

    def _capture(self, session, generation: int) -> None:
        arrivals: deque[float] = deque(maxlen=16)
        last_accepted = time.time()

        while not self._stop.is_set():
            source = self._store.get().sources.camera
            if not source.enabled or self._generation != generation:
                return

            frame = session.read()
            if frame is None:
                raise VideoError(session.error() or "flusso video interrotto")

            # Correzioni immagine (luminosita', contrasto, gamma, auto-livelli):
            # valgono per il riconoscimento e per l'anteprima, cosi' nella GUI
            # si vede esattamente quello che vede il riconoscitore.
            lut = adjustment_lut(
                frame,
                source.roi.as_tuple(),
                brightness=source.brightness,
                contrast=source.contrast,
                gamma=source.gamma,
                auto_levels=source.auto_levels,
            )
            if lut is not None:
                frame = adjust_frame(frame, lut)

            now = time.time()
            with self._lock:
                self._frame = frame
                self._frame_at = now
            self.frames += 1
            arrivals.append(now)
            if len(arrivals) >= 3:
                span = arrivals[-1] - arrivals[0]
                if span > 0:
                    self.fps = (len(arrivals) - 1) / span

            result = recognize(
                frame,
                source.roi.as_tuple(),
                threshold=source.threshold,
                invert=source.invert,
                min_confidence=source.min_confidence,
                require_dot=source.require_dot,
            )
            with self._lock:
                self._last = result
                self._last_at = now

            if result.accepted:
                last_accepted = now
                self._publish_reading(result, source, now)
                if self.state != STATE_LIVE:
                    self._set_state(STATE_LIVE)
            elif now - last_accepted > STALE_AFTER and self.state != STATE_REJECTING:
                log.info(
                    "telecamera: letture scartate (%s), letto %r",
                    result.reason or "motivo non indicato",
                    result.text,
                )
                self._set_state(STATE_REJECTING)

            # Una webcam che smette di produrre fotogrammi non deve bloccare
            # il thread per sempre: read() ha un timeout lato dispositivo.
            if self._stop.is_set():
                return

    def _publish_reading(self, result: Recognition, source: CameraSource, now: float) -> None:
        if result.text == self._candidate:
            self._candidate_count += 1
        else:
            self._candidate = result.text
            self._candidate_count = 1

        already = self._published is not None and self._published.get("text") == result.text
        confirmed = False
        if self._confirm is not None and result.value is not None:
            try:
                confirmed = bool(self._confirm(result.value))
            except Exception:  # pragma: no cover - la conferma non deve rompere
                log.debug("conferma della lettura fallita", exc_info=True)
        if not already and not confirmed and self._candidate_count < STABLE_FRAMES:
            return

        payload = {
            "type": "reading",
            "source": "camera",
            "ts": now,
            "text": result.text,
            "value": result.value,
            "unit": source.unit,
            "decimals": result.decimals,
            "confidence": round(result.confidence, 3),
            "stable": True,
            "confirmed": confirmed,
            "glyphs": [glyph.to_dict() for glyph in result.glyphs],
            "flags": [],
            "overload": False,
        }
        self._published = payload
        if self._on_reading is not None:
            try:
                self._on_reading(payload)
            except Exception:  # pragma: no cover - la lettura non si blocca
                log.debug("hook di lettura della telecamera fallito", exc_info=True)

    # ------------------------------------------------------------------- stato

    def latest_frame(self) -> Frame | None:
        with self._lock:
            return self._frame

    def snapshot(self) -> dict:
        source = self._store.get().sources.camera
        with self._lock:
            frame = self._frame
            frame_at = self._frame_at
            last = self._last
            published = self._published
            backend = self._backend
            device = self._device
            hardware = dict(self._hardware)

        age = None
        if frame_at is not None:
            age = time.time() - frame_at

        return {
            "state": self.state,
            "enabled": source.enabled,
            "backend": backend,
            "device": device,
            "error": self.error,
            "hardware": hardware,
            "frames": self.frames,
            "fps": round(self.fps, 2),
            "frame_age": age,
            "width": frame.width if frame else None,
            "height": frame.height if frame else None,
            "reading": last.to_dict() if last else None,
            "published": published,
        }

    def _set_state(self, state: str, error: str | None = None) -> None:
        changed = state != self.state or error != self.error
        self.state = state
        self.error = error
        if not changed:
            return
        log.info("telecamera %s%s", state, f" ({error})" if error else "")
        if self._publish is not None:
            try:
                self._publish({"type": "camera", **self.snapshot()})
            except Exception:  # pragma: no cover - il bus eventi non deve rompere
                log.debug("notifica stato telecamera fallita", exc_info=True)
