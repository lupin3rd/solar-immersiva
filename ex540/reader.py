"""Lettura del ricevitore USB in un thread dedicato.

Tutto qui dentro e' gia' portabile su Windows: la porta si cerca per VID/PID
con :func:`serial.tools.list_ports.comports`, che restituisce ``/dev/ttyUSB0``
su Linux e ``COM5`` su Windows senza codice condizionale.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Callable

import serial
from serial.tools import list_ports

from .protocol import DecodeError, FrameParser, Reading, decode_frame

log = logging.getLogger(__name__)

#: Identificativo del convertitore USB-seriale Silicon Labs CP2102.
USB_VID = 0x10C4
USB_PID = 0xEA60

BAUD_RATE = 2400

#: XON/XOFF e' quanto riportano gli utilizzatori del prodotto; su un flusso in
#: sola ricezione e' comunque innocuo.
SERIAL_KWARGS = {
    "baudrate": BAUD_RATE,
    "bytesize": 8,
    "parity": "N",
    "stopbits": 1,
    "timeout": 0.2,
    "xonxoff": True,
    "rtscts": False,
    "dsrdtr": False,
}

#: Stati esposti alla UI.
#: off       -> sorgente disabilitata dalla configurazione
#: searching -> ricevitore non trovato
#: error     -> porta trovata ma non apribile
#: waiting   -> porta aperta, nessun campione (multimetro spento o fuori portata)
#: live      -> frame in arrivo
STATE_OFF = "off"
STATE_SEARCHING = "searching"
STATE_ERROR = "error"
STATE_WAITING = "waiting"
STATE_LIVE = "live"


def find_port(explicit: str | None = None) -> str | None:
    """La porta da aprire, o ``None`` se il ricevitore non e' collegato."""
    if explicit:
        return explicit

    candidates = list(list_ports.comports())
    for port in candidates:
        if port.vid == USB_VID and port.pid == USB_PID:
            return port.device
    for port in candidates:
        description = (port.description or "").lower()
        if "cp210" in description:
            return port.device
    return None


def list_serial_ports() -> list[dict]:
    """Porte seriali visibili, con descrizione e VID/PID quando disponibili."""
    ports: list[dict] = []
    for port in sorted(list_ports.comports(), key=lambda item: item.device):
        ports.append(
            {
                "device": port.device,
                "description": port.description or "",
                "vid": f"{port.vid:04x}" if port.vid is not None else "",
                "pid": f"{port.pid:04x}" if port.pid is not None else "",
                "cp210x": port.vid == USB_VID and port.pid == USB_PID,
            }
        )
    return ports


class Reader:
    """Apre la porta, decodifica i frame e li distribuisce ai sottoscrittori."""

    def __init__(
        self,
        port: str | None = None,
        stale_after: float = 2.5,
        retry_delay: float = 2.0,
        on_reading: Callable[[Reading], None] | None = None,
        enabled: bool = True,
    ) -> None:
        self._port = port
        self._stale_after = stale_after
        self._retry_delay = retry_delay
        self._on_reading = on_reading
        self._enabled = enabled
        self._wake = threading.Event()
        # Cambia a ogni modifica della porta scelta: serve a far riaprire il
        # dispositivo anche quando si torna all'autodetect (porta vuota).
        self._port_generation = 0

        self._subscribers: set[queue.Queue] = set()
        self._subscribers_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self.state = STATE_SEARCHING
        self.port_name: str | None = None
        self.last_error: str | None = None
        self.frames = 0
        self.bad_frames = 0
        self.resyncs = 0
        self.last_reading: Reading | None = None
        self.last_frame_time: float | None = None

    # ------------------------------------------------------------------ ciclo

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("reader gia' avviato")
        self._thread = threading.Thread(target=self._run, name="ex540-reader", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def set_reading_hook(self, hook: Callable[[Reading], None] | None) -> None:
        self._on_reading = hook

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        """Accende o spegne la sorgente seriale a caldo.

        Spegnendola la porta viene chiusa (il ciclo di lettura esce appena
        ``read`` torna) e lo stato passa a ``off``; riaccendendola si riapre.
        """
        if enabled == self._enabled:
            return
        self._enabled = enabled
        if not enabled:
            self._set_state(STATE_OFF)
        self._wake.set()

    def set_port(self, port: str | None) -> None:
        """Cambia la porta a caldo; vuota/``None`` torna all'autodetect."""
        wanted = (port or "").strip() or None
        if wanted == self._port:
            return
        self._port = wanted
        self._port_generation += 1
        self._wake.set()

    def _wait(self, seconds: float) -> None:
        self._wake.wait(seconds)
        self._wake.clear()

    def _run(self) -> None:
        while not self._stop.is_set():
            if not self._enabled:
                self._set_state(STATE_OFF)
                self._wait(0.4)
                continue
            generation = self._port_generation
            port = find_port(self._port)
            if port is None:
                self.port_name = None
                self._set_state(STATE_SEARCHING, "ricevitore USB non trovato")
                self._wait(self._retry_delay)
                continue

            try:
                connection = serial.Serial(port, **SERIAL_KWARGS)
            except (serial.SerialException, OSError) as exc:
                self._set_state(STATE_ERROR, f"apertura {port} fallita: {exc}")
                self._wait(self._retry_delay)
                continue

            try:
                self._serve(connection, port, generation)
            except Exception as exc:  # pragma: no cover - rete di sicurezza
                # Un errore imprevisto non deve uccidere il thread di lettura:
                # si chiude la porta e si riprova al giro successivo.
                log.exception("errore imprevisto nel ciclo di lettura")
                self._set_state(STATE_ERROR, f"errore interno: {exc}")
            finally:
                try:
                    connection.close()
                except Exception:  # pragma: no cover - chiusura difensiva
                    log.debug("chiusura porta fallita", exc_info=True)

            if not self._stop.is_set() and self._enabled:
                self._set_state(STATE_SEARCHING, "porta seriale chiusa, riapro...")
                self._wait(self._retry_delay)

    def _serve(self, connection: serial.Serial, port: str, generation: int) -> None:
        # Documentato: senza DTR=1 e RTS=0 alcune unita' non trasmettono.
        # Non tutti i dispositivi espongono le linee di controllo (i pty, per
        # esempio, rifiutano l'ioctl): se il driver non le supporta si legge
        # lo stesso, e il caso resta scritto nel log.
        try:
            connection.dtr = True
            connection.rts = False
        except (OSError, serial.SerialException) as exc:
            log.debug("linee DTR/RTS non impostabili su %s: %s", port, exc)
        try:
            connection.reset_input_buffer()
        except (OSError, serial.SerialException) as exc:
            log.debug("svuotamento del buffer di ingresso fallito: %s", exc)

        parser = FrameParser()
        self.port_name = port
        self._set_state(STATE_WAITING)
        live = False

        while not self._stop.is_set() and self._enabled:
            if generation != self._port_generation:
                # La porta e' cambiata dalla GUI (anche solo tornando
                # all'autodetect): si chiude e si riapre.
                return
            try:
                chunk = connection.read(256)
            except (serial.SerialException, OSError) as exc:
                self._set_state(STATE_ERROR, str(exc))
                return

            now = time.time()
            for nibbles in parser.feed(chunk):
                try:
                    reading = decode_frame(nibbles)
                except DecodeError as exc:
                    self.bad_frames += 1
                    log.debug("frame scartato: %s", exc)
                    continue

                self.frames += 1
                self.last_reading = reading
                self.last_frame_time = now
                if not live:
                    live = True
                    self._set_state(STATE_LIVE)

                # La lettura esce solo dall'hook: il coordinatore delle
                # sorgenti la pubblica sul bus SSE marcata con ``source``.
                # Pubblicarla anche qui la duplicherebbe.
                if self._on_reading is not None:
                    try:
                        self._on_reading(reading)
                    except Exception:  # pragma: no cover - l'invio non blocca la lettura
                        log.debug("hook di lettura fallito", exc_info=True)

            self.resyncs = parser.resyncs

            if live and self.last_frame_time and now - self.last_frame_time > self._stale_after:
                live = False
                self._set_state(STATE_WAITING)

    # ------------------------------------------------------------ sottoscrizioni

    def subscribe(self) -> queue.Queue:
        channel: queue.Queue = queue.Queue(maxsize=64)
        with self._subscribers_lock:
            self._subscribers.add(channel)
        return channel

    def unsubscribe(self, channel: queue.Queue) -> None:
        with self._subscribers_lock:
            self._subscribers.discard(channel)

    def publish(self, event: dict) -> None:
        """Inietta un evento nel flusso SSE (usato dal router di output)."""
        self._broadcast(event)

    def _broadcast(self, event: dict) -> None:
        with self._subscribers_lock:
            channels = list(self._subscribers)
        for channel in channels:
            try:
                channel.put_nowait(event)
            except queue.Full:
                # Client lento: scarta il campione piu' vecchio e riprova.
                try:
                    channel.get_nowait()
                    channel.put_nowait(event)
                except queue.Empty:  # pragma: no cover - corsa rara
                    pass

    def snapshot(self) -> dict:
        age = None
        if self.last_frame_time is not None:
            age = time.time() - self.last_frame_time
        return {
            "state": self.state,
            "enabled": self._enabled,
            "port": self.port_name,
            "error": self.last_error,
            "frames": self.frames,
            "bad_frames": self.bad_frames,
            "resyncs": self.resyncs,
            "age": age,
            "reading": self.last_reading.to_dict() if self.last_reading else None,
        }

    def _set_state(self, state: str, error: str | None = None) -> None:
        changed = state != self.state or error != self.last_error
        self.state = state
        self.last_error = error
        if changed:
            log.info("stato %s%s", state, f" ({error})" if error else "")
            self._broadcast({"type": "status", **self.snapshot()})
