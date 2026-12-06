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

log = logging.getLogger(__name__)

MODES = ("off", "osc", "midi")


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
class AppConfig:
    limits: Limits = field(default_factory=Limits)
    output: OutputConfig = field(default_factory=OutputConfig)

    @classmethod
    def from_dict(cls, raw: Any) -> "AppConfig":
        if not isinstance(raw, dict):
            raise ConfigError("atteso un oggetto JSON con 'limits' e 'output'")
        return cls(
            limits=Limits.from_dict(raw.get("limits")),
            output=OutputConfig.from_dict(raw.get("output")),
        )

    def to_dict(self) -> dict:
        return {"limits": self.limits.to_dict(), "output": self.output.to_dict()}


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
        payload = json.dumps(self._config.to_dict(), indent=2, ensure_ascii=False)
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

    def to_dict(self) -> dict:
        with self._lock:
            return self._config.to_dict()

    def apply(self, raw: Any) -> AppConfig:
        """Valida e applica una configurazione completa, poi la salva."""
        config = AppConfig.from_dict(raw)
        with self._lock:
            self._config = config
        self.save()
        return config
