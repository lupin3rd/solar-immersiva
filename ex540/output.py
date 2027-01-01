"""Invio del valore normalizzato (0.0 - 1.0) su OSC o MIDI.

L'invio avviene in un thread separato: un ricevitore MIDI lento o un host OSC
irraggiungibile non devono mai rallentare il ciclo di lettura della seriale.
"""

from __future__ import annotations

import logging
import queue
import socket
import struct
import threading
import time
from typing import Any, Callable

from .config import ConfigStore, MidiTarget, OscTarget

log = logging.getLogger(__name__)

#: Valore MIDI massimo per un control change.
MIDI_MAX = 127


def _osc_string(text: str) -> bytes:
    """Stringa OSC: UTF-8, terminatore nullo, padding a multiplo di 4."""
    raw = text.encode("utf-8") + b"\x00"
    return raw + b"\x00" * (-len(raw) % 4)


def encode_osc_message(address: str, value: float) -> bytes:
    """Un messaggio OSC con un solo argomento float32.

    Formato: indirizzo, type tag ``,f``, poi il float in big endian.
    """
    return _osc_string(address) + _osc_string(",f") + struct.pack(">f", value)


def to_midi_value(normalized: float) -> int:
    """Da 0.0-1.0 a 0-127."""
    return max(0, min(MIDI_MAX, int(round(normalized * MIDI_MAX))))


class OscSender:
    """Datagramma UDP: non c'e' connessione, quindi non si blocca mai."""

    def __init__(self) -> None:
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._lock = threading.Lock()
        self._target: tuple[str, int] | None = None
        self._address = ""

    def configure(self, target: OscTarget) -> None:
        with self._lock:
            self._target = (target.host, target.port)
            self._address = target.address

    def send(self, value: float) -> None:
        # Configurazione e invio arrivano da thread diversi: si prende una
        # coppia coerente (destinazione, indirizzo) per non spedire il valore
        # al vecchio indirizzo OSC dopo un cambio di configurazione.
        with self._lock:
            target = self._target
            address = self._address
        if target is None:
            raise RuntimeError("destinazione OSC non configurata")
        payload = encode_osc_message(address, value)
        self._socket.sendto(payload, target)

    def close(self) -> None:
        try:
            self._socket.close()
        except OSError:
            pass


class MidiSender:
    """Control change su una porta MIDI locale.

    ``python-rtmidi`` e' una dipendenza opzionale: se manca, l'applicazione
    funziona lo stesso e la modalita' MIDI riporta un errore chiaro.
    """

    def __init__(self) -> None:
        self._out: Any = None
        self._port: str | None = None
        self._channel = 1
        self._control = 1
        self._lock = threading.RLock()

    @staticmethod
    def available() -> bool:
        try:
            import rtmidi  # noqa: F401
        except Exception:
            return False
        return True

    @staticmethod
    def available_ports() -> list[str]:
        try:
            import rtmidi
        except Exception:
            return []
        try:
            probe = rtmidi.MidiOut()
        except Exception:
            return []
        try:
            return list(probe.get_ports())
        except Exception:
            return []
        finally:
            try:
                probe.delete()
            except Exception:
                pass

    def configure(self, target: MidiTarget) -> None:
        with self._lock:
            self._channel = target.channel
            self._control = target.control
            if target.port == self._port and self._out is not None:
                return
            self._close_locked()
            self._port = target.port or None
            if self._port is None:
                return

            try:
                import rtmidi
            except Exception:
                raise RuntimeError(
                    "modulo MIDI non disponibile: installa python-rtmidi"
                ) from None

            ports = self.available_ports()
            match = next(
                (index for index, name in enumerate(ports) if name == self._port), None
            )
            if match is None:
                lowered = self._port.lower()
                match = next(
                    (index for index, name in enumerate(ports) if lowered in name.lower()),
                    None,
                )
            if match is None:
                self._port = None
                raise RuntimeError(
                    f"porta MIDI '{self._port or target.port}' non trovata"
                    + (f" (disponibili: {', '.join(ports)})" if ports else " (nessuna porta)")
                )

            out = rtmidi.MidiOut()
            try:
                out.open_port(match)
            except Exception:
                try:
                    out.delete()
                except Exception:
                    pass
                self._port = None
                raise
            self._out = out
            log.info(
                "MIDI aperto su '%s' (canale %d, CC %d)",
                ports[match], self._channel, self._control,
            )

    def send(self, value: float) -> None:
        with self._lock:
            if self._out is None:
                raise RuntimeError("porta MIDI non configurata")
            status = 0xB0 | (self._channel - 1)
            self._out.send_message([status, self._control, to_midi_value(value)])

    def close(self) -> None:
        with self._lock:
            self._close_locked()
            self._port = None

    def _close_locked(self) -> None:
        if self._out is None:
            return
        try:
            self._out.close_port()
        except Exception:
            pass
        try:
            self._out.delete()
        except Exception:
            pass
        self._out = None


class OutputRouter:
    """Smista il valore normalizzato verso la destinazione configurata."""

    def __init__(
        self,
        store: ConfigStore,
        on_event: Callable[[dict], None] | None = None,
    ) -> None:
        self._store = store
        self._on_event = on_event
        self._queue: queue.Queue[tuple[float, float | None]] = queue.Queue(maxsize=1)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self._osc = OscSender()
        self._midi = MidiSender()

        self._sent = 0
        self._errors = 0
        self._last_value: float | None = None
        self._last_at: float | None = None
        self._last_error: str | None = None

    # ------------------------------------------------------------ ciclo di vita

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="ex540-output", daemon=True)
        self._thread.start()

    def set_event_sink(self, sink: Callable[[dict], None] | None) -> None:
        """Dove pubblicare gli eventi di stato dell'invio."""
        self._on_event = sink

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._osc.close()
        self._midi.close()

    def apply_config(self) -> str | None:
        """(Ri)apre i sender secondo la configurazione. Ritorna un errore o None."""
        output = self._store.get().output
        self._osc.configure(output.osc)
        self._last_error = None
        if output.mode != "midi":
            # In modalita' OSC/off la porta MIDI non serve: non si tiene
            # occupata e un eventuale problema MIDI non disturba l'uscita.
            self._midi.close()
            return None
        if not output.midi.port:
            self._midi.close()
            self._last_error = "nessuna porta MIDI selezionata"
            log.warning("MIDI non disponibile: %s", self._last_error)
            return self._last_error
        try:
            self._midi.configure(output.midi)
        except Exception as exc:
            self._last_error = str(exc)
            log.warning("MIDI non disponibile: %s", exc)
            return self._last_error
        return None

    # ------------------------------------------------------------------ invio

    def submit(self, value: float, level: float | None = None) -> None:
        """Chiamato dal thread di lettura: accoda l'ultimo campione e basta.

        ``level`` e' il valore gia' normalizzato su 0.0 - 1.0, quando chi
        chiama lo ha gia' calcolato (per esempio ammorbidito): si evita di
        rimappare due volte.
        """
        item = (value, level)
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            # Ci interessa solo l'ultimo campione: il vecchio si scarta.
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(item)
            except queue.Full:
                pass

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                value, level = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._deliver(value, level)
            except Exception:  # pragma: no cover - il thread non deve mai morire
                log.exception("errore imprevisto nell'invio")
                self._last_error = "errore interno nell'invio"

    def _deliver(self, value: float, level: float | None = None) -> None:
        output = self._store.get().output
        if output.mode == "off":
            return

        normalized = (
            min(1.0, max(0.0, level))
            if level is not None
            else self._store.limits().normalize(value)
        )
        try:
            if output.mode == "osc":
                self._osc.send(normalized)
            elif output.mode == "midi":
                self._midi.send(normalized)
            else:  # pragma: no cover - mode gia' validato in config
                return
        except Exception as exc:
            self._errors += 1
            self._last_error = str(exc)
            log.debug("invio %s fallito: %s", output.mode, exc)
        else:
            self._sent += 1
            self._last_value = normalized
            self._last_at = time.time()
            self._last_error = None

        if self._on_event is not None:
            try:
                self._on_event({"type": "output", **self.status()})
            except Exception:  # pragma: no cover - il bus eventi non deve rompere
                log.debug("notifica output fallita", exc_info=True)

    def status(self) -> dict:
        output = self._store.get().output
        return {
            "mode": output.mode,
            "sent": self._sent,
            "errors": self._errors,
            "last_value": self._last_value,
            "last_at": self._last_at,
            "last_error": self._last_error,
            "target": output.osc.to_dict() if output.mode == "osc" else (
                output.midi.to_dict() if output.mode == "midi" else None
            ),
        }
