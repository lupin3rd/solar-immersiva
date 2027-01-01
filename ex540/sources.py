"""Le due sorgenti di misura, in parallelo e in aiuto reciproco.

Seriale e telecamera producono lo stesso tipo di dato (un valore numerico) ma
con caratteristiche diverse:

* la **telecamera** legge il display molte volte al secondo (10 di default),
  quindi vede subito un cambio di misura, ma puo' sbagliare una cifra o il
  punto decimale;
* la **seriale RF** arriva a un campione al secondo, ma e' esatta e porta con
  se' unita', flag e overflow.

Questo modulo fa da giunzione e le fa **convivere**:

* pubblica sul bus SSE le letture di *entrambe*, marcate con ``source``;
* manda al router OSC/MIDI un flusso fuso: ogni lettura della sorgente di
  **riferimento** vale sempre (corregge e riallinea), mentre le letture della
  sorgente **veloce** riempiono gli intervalli e vengono accettate solo se non
  stridono con il riferimento (scarto massimo ``match_tolerance``);
* se la veloce tace, resta il riferimento: la misura non si interrompe;
* **corregge da sola il punto decimale** della telecamera quando il riferimento
  dimostra che la lettura e' sbagliata di un fattore dieci (``auto_scale``).

Ogni lettura che esce porta con se' ``used`` (se ha contribuito al valore in
uscita), ``role`` (``fast`` o ``reference``), ``confirmed`` e, quando serve,
``scale`` (la correzione decimale applicata).
"""

from __future__ import annotations

import logging
import math
import threading
import time
from typing import Any, Callable

from .camera import CameraCapture
from .config import ConfigStore
from .output import OutputRouter
from .reader import Reader

log = logging.getLogger(__name__)

#: Quante letture consecutive devono confermare una potenza di dieci prima di
#: applicare (o togliere) la correzione decimale.
SCALE_CONFIRMATIONS = 2

#: Scarto massimo, in decadi, fra rapporto misurato e potenza di dieci.
SCALE_TOLERANCE = 0.02

#: Per quanto tempo una sorgente resta "in uso" dopo l'ultima lettura accettata
#: (serve al badge: "telecamera + seriale", "seriale", ...).
USAGE_WINDOW = 2.0

#: Secondi per portare il livello normalizzato da 0.0 a 1.0 quando sale: un
#: salto verso l'alto si accende piano (fade-in) invece di far lampeggiare il
#: proiettore. Le discese restano immediate, come il valore misurato.
LEVEL_RISE_SECONDS = 1.5


def _other(source: str) -> str:
    return "camera" if source == "serial" else "serial"


class SourceHub:
    """Coordina seriale e telecamera, fonde le letture e le manda in uscita."""

    def __init__(
        self,
        store: ConfigStore,
        reader: Reader,
        camera: CameraCapture,
        router: OutputRouter,
        publish: Callable[[dict], None],
    ) -> None:
        self._store = store
        self._reader = reader
        self._camera = camera
        self._router = router
        self._publish = publish
        self._lock = threading.Lock()

        self._latest: dict[str, dict] = {}
        self._received: dict[str, float] = {}
        self._effective = store.get().sources.active
        self._driver: str | None = None
        self._used_at: dict[str, float] = {}

        # Correzione decimale appresa dal riferimento.
        self._shift = 0
        self._candidate_shift = 0
        self._candidate_count = 0
        self._reference_unit: str | None = None

        # Livello normalizzato pubblicato: sale piano, scende subito.
        self._level: float | None = None
        self._level_at = 0.0
        limits = store.get().limits
        self._limits = (limits.min, limits.max)

        # La telecamera chiede qui se una lettura e' coerente col riferimento,
        # cosi' puo' pubblicarla subito senza aspettare la stabilizzazione.
        self._camera.set_confirm_hook(self.confirm)

    # ------------------------------------------------------------ ciclo di vita

    def start(self) -> None:
        self._camera.start()
        self._reader.start()

    def stop(self) -> None:
        self._reader.stop()
        self._camera.stop()

    def apply_config(self) -> None:
        """Applica abilitazioni e impostazioni della telecamera a caldo."""
        config = self._store.get()
        sources = config.sources
        limits = (config.limits.min, config.limits.max)
        self._reader.set_enabled(sources.serial.enabled)
        self._reader.set_port(sources.serial.port)
        # La telecamera rilegge da sola la configurazione: basta svegliarla.
        self._camera.apply_config()
        with self._lock:
            if limits != self._limits:
                self._limits = limits
                # Il livello ammorbidito era calcolato con i limiti vecchi: la
                # prossima lettura deve ripartire subito dal valore vero.
                self._level = None
                self._level_at = 0.0
            can_scale = (
                sources.auto_scale
                and sources.fuse
                and sources.serial.enabled
                and sources.camera.enabled
            )
            if not can_scale and (self._shift or self._candidate_count):
                self._reset_scale_locked()
            if not sources.serial.enabled:
                self._clear_source_locked("serial")
            if not sources.camera.enabled:
                self._clear_source_locked("camera")
        self._effective = self.effective()
        self.publish_status()

    def _reset_scale_locked(self) -> None:
        self._shift = 0
        self._candidate_shift = 0
        self._candidate_count = 0

    def _clear_source_locked(self, source: str) -> None:
        """Dimentica i dati di una sorgente appena spenta."""
        self._latest.pop(source, None)
        self._received.pop(source, None)
        self._used_at.pop(source, None)

    # ---------------------------------------------------------------- ruoli

    def active(self) -> str:
        """La sorgente preferita (veloce): quella scelta nella configurazione."""
        return self._store.get().sources.active

    def reference(self) -> str | None:
        """La sorgente di riferimento, o ``None`` se la fusione e' spenta.

        Con entrambe le sorgenti accese il riferimento e' sempre la seriale RF:
        e' l'unica misura esatta e con una scala affidabile. La telecamera e'
        la sorgente veloce che riempie gli intervalli. Scegliere la seriale
        come sorgente attiva non deve ribaltare i ruoli e far scartare la
        misura esatta per colpa di una lettura della telecamera.
        """
        sources = self._store.get().sources
        if not sources.fuse:
            return None
        if sources.serial.enabled and sources.camera.enabled:
            return "serial"
        return None

    def _enabled(self, source: str) -> bool:
        sources = self._store.get().sources
        return sources.serial.enabled if source == "serial" else sources.camera.enabled

    # -------------------------------------------------------------- letture

    def on_serial(self, reading) -> None:
        self._dispatch(
            "serial",
            {"type": "reading", "source": "serial", "ts": time.time(), **reading.to_dict()},
        )

    def on_camera(self, payload: dict) -> None:
        self._dispatch("camera", payload)

    def _dispatch(self, source: str, payload: dict) -> None:
        now = time.monotonic()
        sources = self._store.get().sources
        reference = self.reference()

        with self._lock:
            self._latest[source] = payload
            self._received[source] = now
            reference_payload = self._fresh_payload(reference, now)
            # La seriale e' l'unica sorgente con una scala affidabile: serve
            # a correggere il punto decimale della telecamera.
            serial_payload = (
                self._fresh_payload("serial", now)
                if sources.fuse and sources.serial.enabled
                else None
            )

        if source == reference:
            with self._lock:
                self._track_reference_unit(payload)

        if source == "camera" and serial_payload is not None:
            self._learn_scale(payload.get("value"), serial_payload)
        with self._lock:
            shift = self._shift
        payload = self._apply_shift(payload, source == "camera", shift)

        used = self._accept(source, payload, reference, reference_payload)
        level = self._ramp(payload.get("value"), now) if used else None
        payload = {
            **payload,
            "role": "reference" if source == reference else "fast",
            "used": used,
            # La correzione decimale riguarda solo la telecamera.
            "scale": 10 ** shift if shift and source == "camera" else 1,
        }
        if level is not None:
            payload["level"] = level
        if source != reference and reference_payload is not None:
            payload["delta"] = payload["value"] - reference_payload["value"] if (
                payload.get("value") is not None
            ) else None
            payload["confirmed"] = used

        # Nello snapshot si tiene la versione corretta: la GUI deve vedere lo
        # stesso numero che e' stato pubblicato.
        with self._lock:
            self._latest[source] = payload

        self._publish(payload)

        if used and payload.get("value") is not None:
            self._router.submit(payload["value"], level=level)
            with self._lock:
                self._driver = source
                self._used_at[source] = now

        effective = self.effective()
        if effective != self._effective:
            self._effective = effective
            log.info("sorgente in uso: %s", effective)
            self.publish_status()

    def _accept(
        self,
        source: str,
        payload: dict,
        reference: str | None,
        reference_payload: dict | None,
    ) -> bool:
        """Se questa lettura deve entrare nel flusso di uscita."""
        if payload.get("value") is None or payload.get("overload"):
            return False
        if reference is None:
            # Fusione spenta: vale solo la sorgente in uso (con l'eventuale
            # riserva, se la preferita tace).
            return source == self.effective()
        if source == reference:
            return True

        sources = self._store.get().sources
        if reference_payload is None:
            # Nessun riferimento fresco: la veloce e' tutto quello che c'e'.
            return True
        if self._reference_disagrees(payload["value"], reference_payload, sources.match_tolerance):
            log.debug(
                "lettura %s scartata: %.6g contro riferimento %.6g",
                source, payload["value"], reference_payload["value"],
            )
            return False
        return True

    # ------------------------------------------------------------ livello

    def _ramp(self, value: Any, now: float) -> float:
        """Livello normalizzato da pubblicare: sale piano, scende subito.

        Il valore misurato resta quello vero; qui si ammorbidisce solo la
        salita del livello 0.0 - 1.0 che alimenta lancetta e uscita OSC/MIDI.
        """
        target = self._store.limits().normalize(float(value))
        with self._lock:
            previous = self._level
            if previous is None or target <= previous:
                level = target
            else:
                elapsed = max(0.0, now - self._level_at)
                level = min(target, previous + elapsed / LEVEL_RISE_SECONDS)
            self._level = level
            self._level_at = now
        return level

    @staticmethod
    def _reference_disagrees(value: float, reference: dict, tolerance: float) -> bool:
        reference_value = reference.get("value")
        if reference_value is None:
            return False
        decimals = int(reference.get("decimals") or 0)
        # Pavimento assoluto: con il display a zero lo scarto relativo non
        # avrebbe senso (qualunque valore sarebbe "enorme").
        floor = 5 * 10 ** (-decimals) if decimals > 0 else 0.0
        limit = max(tolerance * abs(reference_value), floor)
        return abs(value - reference_value) > limit

    # ------------------------------------------------- correzione decimale

    def _track_reference_unit(self, payload: dict) -> None:
        unit = payload.get("unit")
        if self._reference_unit is not None and unit != self._reference_unit:
            # Cambio di unita' (cambio di portata): si smette di imparare per
            # un attimo, per non scambiare il salto per un punto decimale.
            self._candidate_count = 0
        self._reference_unit = unit

    def _learn_scale(self, value: Any, reference: dict) -> None:
        sources = self._store.get().sources
        if not sources.auto_scale or value is None or reference.get("overload"):
            return
        with self._lock:
            self._learn_scale_locked(value, reference)

    def _learn_scale_locked(self, value: Any, reference: dict) -> None:
        reference_value = reference.get("value")
        if not reference_value or not value:
            return

        ratio = reference_value / value
        if ratio <= 0 or not math.isfinite(ratio):
            return
        log_ratio = math.log10(ratio)
        decade = round(log_ratio)
        # Una correzione oltre le nove decadi non e' un punto decimale perso:
        # e' una lettura completamente diversa (o un valore assurdo).
        if abs(decade) > 9 or abs(log_ratio - decade) > SCALE_TOLERANCE:
            self._candidate_count = 0
            return

        if decade == self._candidate_shift:
            self._candidate_count += 1
        else:
            self._candidate_shift = decade
            self._candidate_count = 1

        if self._candidate_count >= SCALE_CONFIRMATIONS and decade != self._shift:
            self._shift = decade
            if decade:
                log.info(
                    "correzione decimale della telecamera: x%g (appresa dal riferimento)",
                    10.0 ** decade,
                )
            else:
                log.info("correzione decimale della telecamera rimossa")

    def _apply_shift(
        self, payload: dict, allowed: bool, shift: int | None = None
    ) -> dict:
        if shift is None:
            shift = self._shift
        if not allowed or not shift or payload.get("value") is None:
            return payload
        factor = 10.0 ** shift
        decimals = payload.get("decimals")
        corrected = {
            **payload,
            "raw_value": payload["value"],
            "value": payload["value"] * factor,
        }
        if isinstance(decimals, int):
            corrected["decimals"] = max(0, decimals - shift)
        return corrected

    # ---------------------------------------------------------------- conferma

    def confirm(self, value: float) -> bool:
        """La telecamera chiede: questa lettura e' coerente col riferimento?"""
        now = time.monotonic()
        reference = self.reference()
        with self._lock:
            payload = self._fresh_payload(reference, now)
            shift = self._shift
        if payload is None:
            return False
        corrected = value * (10.0 ** shift) if shift else value
        return not self._reference_disagrees(
            corrected, payload, self._store.get().sources.match_tolerance
        )

    # -------------------------------------------------------------------- stato

    def _fresh_payload(self, source: str | None, now: float) -> dict | None:
        """Ultima lettura di ``source``, se ancora fresca. Chiamare col lock."""
        if source is None:
            return None
        payload = self._latest.get(source)
        received = self._received.get(source)
        if payload is None or received is None or payload.get("value") is None:
            return None
        # Una misura in overflow non e' un valore utilizzabile come riferimento
        # ne' come lettura fresca.
        if payload.get("overload"):
            return None
        if now - received > self._store.get().sources.fallback_after:
            return None
        return payload

    def _fresh(self, source: str) -> bool:
        with self._lock:
            return self._fresh_payload(source, time.monotonic()) is not None

    def effective(self) -> str:
        """Quale sorgente sta tenendo in vita la misura.

        E' la preferita finche' produce letture; altrimenti il riferimento
        (``fallback_after`` secondi di silenzio). Serve al badge della GUI.
        """
        sources = self._store.get().sources
        primary = sources.active
        if not sources.fallback:
            return primary
        now = time.monotonic()
        with self._lock:
            if self._enabled(primary) and self._fresh_payload(primary, now) is not None:
                return primary
            backup = _other(primary)
            if self._enabled(backup) and self._fresh_payload(backup, now) is not None:
                return backup
        return primary

    def used_sources(self) -> list[str]:
        """Sorgenti che hanno alimentato l'uscita negli ultimi secondi."""
        now = time.monotonic()
        with self._lock:
            return [
                source
                for source in ("serial", "camera")
                if now - self._used_at.get(source, 0.0) <= USAGE_WINDOW
            ]

    def mode(self) -> str:
        """``fused``, ``serial``, ``camera`` o ``none``: chi sta dando il valore."""
        used = self.used_sources()
        if len(used) > 1:
            return "fused"
        if used:
            return used[0]
        return "none"

    def latest(self, source: str) -> dict | None:
        with self._lock:
            return self._latest.get(source)

    def snapshot(self) -> dict:
        sources = self._store.get().sources
        camera = self._camera.snapshot()
        with self._lock:
            shift = self._shift
            driver = self._driver
        if shift and isinstance(camera.get("reading"), dict):
            # La GUI deve vedere la stessa cifra che e' stata pubblicata.
            reading = self._apply_shift(camera["reading"], True, shift)
            reading["scale"] = 10 ** shift
            camera["reading"] = reading
        return {
            "active": sources.active,
            "effective": self.effective(),
            "reference": self.reference(),
            "driver": driver,
            "mode": self.mode(),
            "used_sources": self.used_sources(),
            "fallback": sources.fallback,
            "fallback_after": sources.fallback_after,
            "fuse": sources.fuse,
            "match_tolerance": sources.match_tolerance,
            "auto_scale": sources.auto_scale,
            "scale": 10 ** shift if shift else 1,
            "serial": {
                "enabled": sources.serial.enabled,
                **self._reader.snapshot(),
                "last": self.latest("serial"),
            },
            "camera": {**camera, "last": self.latest("camera")},
        }

    def publish_status(self) -> None:
        self._publish({"type": "sources", **self.snapshot()})
