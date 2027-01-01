"""Configurazione dell'applicazione, persistita su file JSON.

Sta sul server, non nel browser, per una ragione precisa: il valore
normalizzato da inviare in OSC/MIDI lo calcola il server (un browser non puo'
mandare UDP), e deve essere esattamente lo stesso che la lancetta mostra.
Tenendo qui i limiti esiste una sola fonte di verita'.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .vision import (
    BRIGHTNESS_RANGE,
    CONTRAST_RANGE,
    GAMMA_RANGE,
    INVERT_AUTO,
    INVERT_MODES,
)

log = logging.getLogger(__name__)

MODES = ("off", "osc", "midi")

#: Le due sorgenti di misura, indipendenti e abilitabili separatamente.
SOURCES = ("serial", "camera")

#: Backend di acquisizione video: "auto" sceglie opencv se c'e', poi ffmpeg.
CAMERA_BACKENDS = ("auto", "opencv", "ffmpeg")

#: I valori dei controlli hardware dipendono dal driver della webcam: si
#: accettano numeri interi ragionevoli e si lascia al driver l'ultima parola.
HARDWARE_VALUE_RANGE = (-1_000_000, 1_000_000)


class ConfigError(ValueError):
    """Configurazione rifiutata, con messaggio gia' pronto per l'utente."""


def _as_float(raw: Any, name: str) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ConfigError(f"{name}: atteso un numero") from None
    if not math.isfinite(value):
        raise ConfigError(f"{name}: atteso un numero finito")
    return value


def _as_int(raw: Any, name: str) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ConfigError(f"{name}: atteso un numero intero") from None
    return value


def _as_text(raw: Any, name: str) -> str:
    return str(raw if raw is not None else "").strip()


def _as_bool(raw: Any, name: str) -> bool:
    if isinstance(raw, bool):
        return raw
    text = _as_text(raw, name).lower()
    if text in ("1", "true", "on", "si", "si'", "yes"):
        return True
    if text in ("0", "false", "off", "no", ""):
        return False
    raise ConfigError(f"{name}: atteso true o false")


@dataclass
class OscTarget:
    host: str = "127.0.0.1"
    port: int = 9000
    address: str = "/ex540/level"

    @classmethod
    def from_dict(cls, raw: Any) -> "OscTarget":
        if not isinstance(raw, dict):
            raise ConfigError("osc: atteso un oggetto")
        target = cls(
            host=_as_text(raw.get("host", cls.host), "osc.host"),
            port=_as_int(raw.get("port", cls.port), "osc.port"),
            address=_as_text(raw.get("address", cls.address), "osc.address"),
        )
        if not target.host:
            raise ConfigError("osc.host non puo' essere vuoto")
        if not 1 <= target.port <= 65535:
            raise ConfigError("osc.port deve stare fra 1 e 65535")
        if not target.address.startswith("/"):
            raise ConfigError("osc.address deve iniziare con '/'")
        if any(char.isspace() for char in target.address):
            raise ConfigError("osc.address non puo' contenere spazi")
        return target

    def to_dict(self) -> dict:
        return {"host": self.host, "port": self.port, "address": self.address}


@dataclass
class MidiTarget:
    port: str = ""
    channel: int = 1
    control: int = 1

    @classmethod
    def from_dict(cls, raw: Any) -> "MidiTarget":
        if not isinstance(raw, dict):
            raise ConfigError("midi: atteso un oggetto")
        target = cls(
            port=_as_text(raw.get("port", cls.port), "midi.port"),
            channel=_as_int(raw.get("channel", cls.channel), "midi.channel"),
            control=_as_int(raw.get("control", cls.control), "midi.control"),
        )
        if not 1 <= target.channel <= 16:
            raise ConfigError("midi.channel deve stare fra 1 e 16")
        if not 0 <= target.control <= 127:
            raise ConfigError("midi.control deve stare fra 0 e 127")
        return target

    def to_dict(self) -> dict:
        return {"port": self.port, "channel": self.channel, "control": self.control}


@dataclass
class OutputConfig:
    mode: str = "off"
    osc: OscTarget = field(default_factory=OscTarget)
    midi: MidiTarget = field(default_factory=MidiTarget)

    @classmethod
    def from_dict(cls, raw: Any) -> "OutputConfig":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ConfigError("output: atteso un oggetto")
        mode = _as_text(raw.get("mode", cls.mode), "output.mode").lower()
        if mode not in MODES:
            raise ConfigError(f"output.mode deve essere uno fra: {', '.join(MODES)}")
        return cls(
            mode=mode,
            osc=OscTarget.from_dict(raw.get("osc") or {}),
            midi=MidiTarget.from_dict(raw.get("midi") or {}),
        )

    def to_dict(self) -> dict:
        return {"mode": self.mode, "osc": self.osc.to_dict(), "midi": self.midi.to_dict()}


@dataclass
class Limits:
    min: float = 0.0
    max: float = 20.0

    @classmethod
    def from_dict(cls, raw: Any) -> "Limits":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ConfigError("limits: atteso un oggetto")
        limits = cls(
            min=_as_float(raw.get("min", cls.min), "limits.min"),
            max=_as_float(raw.get("max", cls.max), "limits.max"),
        )
        if limits.max <= limits.min:
            raise ConfigError("limits: il massimo deve essere maggiore del minimo")
        return limits

    def to_dict(self) -> dict:
        return {"min": self.min, "max": self.max}

    def normalize(self, value: float) -> float:
        """Rimappa su [0.0, 1.0] con saturazione ai bordi."""
        ratio = (value - self.min) / (self.max - self.min)
        return min(1.0, max(0.0, ratio))


@dataclass
class Roi:
    """Regione di interesse normalizzata (0..1) sul fotogramma della webcam."""

    x: float = 0.22
    y: float = 0.34
    w: float = 0.56
    h: float = 0.24

    @classmethod
    def from_dict(cls, raw: Any) -> "Roi":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ConfigError("sources.camera.roi: atteso un oggetto")
        roi = cls(
            x=_as_float(raw.get("x", cls.x), "sources.camera.roi.x"),
            y=_as_float(raw.get("y", cls.y), "sources.camera.roi.y"),
            w=_as_float(raw.get("w", cls.w), "sources.camera.roi.w"),
            h=_as_float(raw.get("h", cls.h), "sources.camera.roi.h"),
        )
        if not (0.0 <= roi.x < 1.0 and 0.0 <= roi.y < 1.0):
            raise ConfigError("sources.camera.roi: x e y devono stare fra 0 e 1")
        if not (0.01 <= roi.w <= 1.0 and 0.01 <= roi.h <= 1.0):
            raise ConfigError("sources.camera.roi: larghezza e altezza fuori intervallo")
        if roi.x + roi.w > 1.0001 or roi.y + roi.h > 1.0001:
            raise ConfigError("sources.camera.roi: la regione esce dal fotogramma")
        return roi

    def to_dict(self) -> dict:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}

    def as_tuple(self) -> tuple[float, float, float, float]:
        return (self.x, self.y, self.w, self.h)


@dataclass
class SerialSource:
    """Sorgente seriale: il ricevitore RF in dotazione al multimetro."""

    enabled: bool = True
    #: Porta esplicita (``COM5``, ``/dev/ttyUSB0``). Vuota = autodetect CP210x.
    port: str = ""

    @classmethod
    def from_dict(cls, raw: Any) -> "SerialSource":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ConfigError("sources.serial: atteso un oggetto")
        port = _as_text(raw.get("port", cls.port), "sources.serial.port")
        if len(port) > 64:
            raise ConfigError("sources.serial.port: massimo 64 caratteri")
        return cls(
            enabled=_as_bool(raw.get("enabled", cls.enabled), "sources.serial.enabled"),
            port=port,
        )

    def to_dict(self) -> dict:
        return {"enabled": self.enabled, "port": self.port}


@dataclass
class CameraHardware:
    """Controlli hardware della webcam, applicati dal backend OpenCV.

    ``None`` significa "lascia com'e'": ogni webcam espone valori e intervalli
    diversi (spesso li si legge con ``v4l2-ctl --list-ctrls``), quindi si tocca
    solo quello che l'utente ha indicato. Con il backend ``ffmpeg`` questi
    controlli non sono disponibili.
    """

    brightness: int | None = None
    contrast: int | None = None
    gain: int | None = None
    exposure: int | None = None
    auto_exposure: bool | None = None

    @classmethod
    def from_dict(cls, raw: Any) -> "CameraHardware":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ConfigError("sources.camera.hardware: atteso un oggetto")

        def number(name: str) -> int | None:
            value = raw.get(name)
            if value is None or (isinstance(value, str) and not value.strip()):
                return None
            number = _as_int(value, f"sources.camera.hardware.{name}")
            if not HARDWARE_VALUE_RANGE[0] <= number <= HARDWARE_VALUE_RANGE[1]:
                raise ConfigError(
                    f"sources.camera.hardware.{name} deve stare fra "
                    f"{HARDWARE_VALUE_RANGE[0]} e {HARDWARE_VALUE_RANGE[1]}"
                )
            return number

        auto = raw.get("auto_exposure")
        if auto is None or (isinstance(auto, str) and not auto.strip()):
            auto_exposure = None
        else:
            auto_exposure = _as_bool(auto, "sources.camera.hardware.auto_exposure")
        return cls(
            brightness=number("brightness"),
            contrast=number("contrast"),
            gain=number("gain"),
            exposure=number("exposure"),
            auto_exposure=auto_exposure,
        )

    def to_dict(self) -> dict:
        return {
            "brightness": self.brightness,
            "contrast": self.contrast,
            "gain": self.gain,
            "exposure": self.exposure,
            "auto_exposure": self.auto_exposure,
        }


@dataclass
class CameraSource:
    """Sorgente video: webcam puntata sul display del multimetro."""

    enabled: bool = False
    backend: str = "auto"
    device: str = ""
    width: int = 640
    height: int = 480
    fps: float = 10.0
    roi: Roi = field(default_factory=Roi)
    threshold: int = 0
    invert: str = INVERT_AUTO
    min_confidence: float = 0.55
    #: Correzioni immagine applicate prima del riconoscimento (anteprima
    #: compresa): servono quando la luce ambientale cambia.
    brightness: int = 0
    contrast: float = 1.0
    gamma: float = 1.0
    #: Allarga i livelli della regione di interesse fra l'1% e il 99%.
    auto_levels: bool = False
    #: Controlli hardware (solo backend OpenCV): esposizione, guadagno, ...
    hardware: CameraHardware = field(default_factory=CameraHardware)
    #: Scarta le letture in cui il punto decimale non e' stato riconosciuto:
    #: senza punto il numero puo' valere dieci o cento volte quello vero.
    require_dot: bool = True
    unit: str = "V DC"

    @classmethod
    def from_dict(cls, raw: Any) -> "CameraSource":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ConfigError("sources.camera: atteso un oggetto")
        camera = cls(
            enabled=_as_bool(raw.get("enabled", cls.enabled), "sources.camera.enabled"),
            backend=_as_text(raw.get("backend", cls.backend), "sources.camera.backend").lower(),
            device=_as_text(raw.get("device", cls.device), "sources.camera.device"),
            width=_as_int(raw.get("width", cls.width), "sources.camera.width"),
            height=_as_int(raw.get("height", cls.height), "sources.camera.height"),
            fps=_as_float(raw.get("fps", cls.fps), "sources.camera.fps"),
            roi=Roi.from_dict(raw.get("roi")),
            threshold=_as_int(raw.get("threshold", cls.threshold), "sources.camera.threshold"),
            invert=_as_text(raw.get("invert", cls.invert), "sources.camera.invert").lower(),
            min_confidence=_as_float(
                raw.get("min_confidence", cls.min_confidence), "sources.camera.min_confidence"
            ),
            brightness=_as_int(raw.get("brightness", cls.brightness), "sources.camera.brightness"),
            contrast=_as_float(raw.get("contrast", cls.contrast), "sources.camera.contrast"),
            gamma=_as_float(raw.get("gamma", cls.gamma), "sources.camera.gamma"),
            auto_levels=_as_bool(
                raw.get("auto_levels", cls.auto_levels), "sources.camera.auto_levels"
            ),
            hardware=CameraHardware.from_dict(raw.get("hardware")),
            require_dot=_as_bool(
                raw.get("require_dot", cls.require_dot), "sources.camera.require_dot"
            ),
            unit=_as_text(raw.get("unit", cls.unit), "sources.camera.unit"),
        )
        if camera.backend not in CAMERA_BACKENDS:
            raise ConfigError(
                f"sources.camera.backend deve essere uno fra: {', '.join(CAMERA_BACKENDS)}"
            )
        if not 64 <= camera.width <= 3840 or not 48 <= camera.height <= 2160:
            raise ConfigError("sources.camera: risoluzione fuori intervallo (64..3840 x 48..2160)")
        if not 0.5 <= camera.fps <= 30:
            raise ConfigError("sources.camera.fps deve stare fra 0.5 e 30")
        if not 0 <= camera.threshold <= 255:
            raise ConfigError("sources.camera.threshold deve stare fra 0 (auto) e 255")
        if camera.invert not in INVERT_MODES:
            raise ConfigError(
                f"sources.camera.invert deve essere uno fra: {', '.join(INVERT_MODES)}"
            )
        if not 0.0 <= camera.min_confidence <= 1.0:
            raise ConfigError("sources.camera.min_confidence deve stare fra 0 e 1")
        if not BRIGHTNESS_RANGE[0] <= camera.brightness <= BRIGHTNESS_RANGE[1]:
            raise ConfigError(
                "sources.camera.brightness deve stare fra "
                f"{BRIGHTNESS_RANGE[0]} e {BRIGHTNESS_RANGE[1]}"
            )
        if not CONTRAST_RANGE[0] <= camera.contrast <= CONTRAST_RANGE[1]:
            raise ConfigError(
                "sources.camera.contrast deve stare fra "
                f"{CONTRAST_RANGE[0]} e {CONTRAST_RANGE[1]}"
            )
        if not GAMMA_RANGE[0] <= camera.gamma <= GAMMA_RANGE[1]:
            raise ConfigError(
                "sources.camera.gamma deve stare fra "
                f"{GAMMA_RANGE[0]} e {GAMMA_RANGE[1]}"
            )
        if len(camera.unit) > 16:
            raise ConfigError("sources.camera.unit: massimo 16 caratteri")
        return camera

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "backend": self.backend,
            "device": self.device,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "roi": self.roi.to_dict(),
            "threshold": self.threshold,
            "invert": self.invert,
            "min_confidence": self.min_confidence,
            "brightness": self.brightness,
            "contrast": self.contrast,
            "gamma": self.gamma,
            "auto_levels": self.auto_levels,
            "hardware": self.hardware.to_dict(),
            "require_dot": self.require_dot,
            "unit": self.unit,
        }


@dataclass
class SourcesConfig:
    """Quali sorgenti sono attive e quale alimenta lancetta e uscita OSC/MIDI."""

    active: str = "serial"
    #: Se la sorgente attiva tace, si usa l'altra (purche' accesa e fresca).
    fallback: bool = True
    #: Dopo quanti secondi senza letture la sorgente attiva e' considerata muta.
    fallback_after: float = 2.5
    #: Fusione: l'altra sorgente fa da riferimento. Le sue letture valgono
    #: sempre, quelle della sorgente attiva riempiono gli intervalli e vengono
    #: accettate solo se non stridono con il riferimento.
    fuse: bool = True
    #: Scarto massimo, in frazione del riferimento, fra le due letture.
    match_tolerance: float = 0.5
    #: Corregge da solo un punto decimale perso dalla telecamera, usando il
    #: riferimento come verita'.
    auto_scale: bool = True
    serial: SerialSource = field(default_factory=SerialSource)
    camera: CameraSource = field(default_factory=CameraSource)

    @classmethod
    def from_dict(cls, raw: Any) -> "SourcesConfig":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ConfigError("sources: atteso un oggetto")
        active = _as_text(raw.get("active", cls.active), "sources.active").lower()
        if active not in SOURCES:
            raise ConfigError(f"sources.active deve essere uno fra: {', '.join(SOURCES)}")

        sources = cls(
            active=active,
            fallback=_as_bool(raw.get("fallback", cls.fallback), "sources.fallback"),
            fallback_after=_as_float(
                raw.get("fallback_after", cls.fallback_after), "sources.fallback_after"
            ),
            fuse=_as_bool(raw.get("fuse", cls.fuse), "sources.fuse"),
            match_tolerance=_as_float(
                raw.get("match_tolerance", cls.match_tolerance), "sources.match_tolerance"
            ),
            auto_scale=_as_bool(raw.get("auto_scale", cls.auto_scale), "sources.auto_scale"),
            serial=SerialSource.from_dict(raw.get("serial")),
            camera=CameraSource.from_dict(raw.get("camera")),
        )
        if not 0.2 <= sources.fallback_after <= 60:
            raise ConfigError("sources.fallback_after deve stare fra 0.2 e 60 secondi")
        if not 0.0 <= sources.match_tolerance <= 5.0:
            raise ConfigError("sources.match_tolerance deve stare fra 0 e 5 (frazione)")
        return sources

    def to_dict(self) -> dict:
        return {
            "active": self.active,
            "fallback": self.fallback,
            "fallback_after": self.fallback_after,
            "fuse": self.fuse,
            "match_tolerance": self.match_tolerance,
            "auto_scale": self.auto_scale,
            "serial": self.serial.to_dict(),
            "camera": self.camera.to_dict(),
        }


@dataclass
class AppConfig:
    limits: Limits = field(default_factory=Limits)
    output: OutputConfig = field(default_factory=OutputConfig)
    sources: SourcesConfig = field(default_factory=SourcesConfig)

    @classmethod
    def from_dict(cls, raw: Any) -> "AppConfig":
        if not isinstance(raw, dict):
            raise ConfigError("atteso un oggetto JSON con 'limits', 'output' e 'sources'")
        return cls(
            limits=Limits.from_dict(raw.get("limits")),
            output=OutputConfig.from_dict(raw.get("output")),
            sources=SourcesConfig.from_dict(raw.get("sources")),
        )

    def to_dict(self) -> dict:
        return {
            "limits": self.limits.to_dict(),
            "output": self.output.to_dict(),
            "sources": self.sources.to_dict(),
        }


class ConfigStore:
    """Configurazione corrente, con accesso thread-safe e salvataggio su file."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._config = AppConfig()
        self.load()

    @property
    def path(self) -> Path | None:
        return self._path

    def load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            config = AppConfig.from_dict(raw)
        except (OSError, ValueError) as exc:
            # Un file rotto non deve impedire l'avvio: si riparte dai default.
            log.warning("configurazione illeggibile (%s), uso i default", exc)
            return
        with self._lock:
            self._config = config
        log.info("configurazione caricata da %s", self._path)

    def save(self) -> None:
        if self._path is None:
            return
        with self._lock:
            self._write_locked(self._config)

    def _write_locked(self, config: AppConfig) -> None:
        """Scrive ``config`` su file. Chiamare col lock gia' acquisito."""
        if self._path is None:
            return
        payload = json.dumps(config.to_dict(), indent=2, ensure_ascii=False)
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # Scrittura atomica: un crash a meta' non lascia un file troncato.
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=self._path.parent, delete=False
            ) as handle:
                handle.write(payload + "\n")
                temporary = handle.name
            os.replace(temporary, self._path)
        except OSError as exc:
            log.warning("salvataggio configurazione fallito: %s", exc)

    def get(self) -> AppConfig:
        with self._lock:
            return self._config

    def limits(self) -> Limits:
        with self._lock:
            return self._config.limits

    def sources(self) -> SourcesConfig:
        with self._lock:
            return self._config.sources

    def to_dict(self) -> dict:
        with self._lock:
            return self._config.to_dict()

    def apply(self, raw: Any) -> AppConfig:
        """Valida e applica una configurazione completa, poi la salva.

        Salvataggio e aggiornamento in memoria stanno sotto lo stesso lock:
        due POST concorrenti non possono lasciare il file con una configurazione
        diversa da quella in vigore.
        """
        config = AppConfig.from_dict(raw)
        with self._lock:
            self._config = config
            self._write_locked(config)
        return config
