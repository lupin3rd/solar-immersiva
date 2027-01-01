"""Server HTTP minimale: dashboard statica, stream SSE, API di configurazione.

Solo libreria standard. L'API di configurazione esiste perche' l'invio OSC/MIDI
lo fa il server: il browser non puo' spedire datagrammi UDP ne' pilotare porte
MIDI locali.
"""

from __future__ import annotations

import json
import logging
import queue
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from . import __version__
from .camera import CameraCapture, list_devices
from .config import ConfigError, ConfigStore
from .output import MidiSender, OutputRouter
from .reader import Reader, list_serial_ports
from .sources import SourceHub

log = logging.getLogger(__name__)


def _static_dir() -> Path:
    """Cartella della dashboard: accanto al pacchetto o dentro il bundle."""
    bundled = getattr(sys, "_MEIPASS", None)
    if bundled is not None:
        return Path(bundled) / "static"
    return Path(__file__).resolve().parent.parent / "static"


STATIC_DIR = _static_dir()
INDEX_FILE = STATIC_DIR / "index.html"

#: Invio di un commento SSE se non ci sono eventi per questo tempo.
KEEPALIVE_SECONDS = 10.0

#: Limite di sicurezza sul corpo delle richieste POST.
MAX_BODY_BYTES = 64 * 1024


class Handler(BaseHTTPRequestHandler):
    server_version = f"ex540/{__version__}"
    protocol_version = "HTTP/1.1"

    @property
    def reader(self) -> Reader:
        return self.server.reader  # type: ignore[attr-defined]

    @property
    def store(self) -> ConfigStore:
        return self.server.store  # type: ignore[attr-defined]

    @property
    def router(self) -> OutputRouter:
        return self.server.router  # type: ignore[attr-defined]

    @property
    def camera(self) -> CameraCapture:
        return self.server.camera  # type: ignore[attr-defined]

    @property
    def hub(self) -> SourceHub:
        return self.server.hub  # type: ignore[attr-defined]

    # ------------------------------------------------------------------ rotte

    def do_GET(self) -> None:  # noqa: N802 - nome imposto da http.server
        path = self.path.split("?", 1)[0]

        if path in ("/", "/index.html"):
            self._send_index()
        elif path == "/events":
            self._stream()
        elif path == "/api/state":
            self._send_json(
                {
                    **self.reader.snapshot(),
                    "config": self.store.to_dict(),
                    "output": self.router.status(),
                    "sources": self.hub.snapshot(),
                }
            )
        elif path == "/api/camera/frame":
            self._send_frame()
        elif path == "/api/camera/devices":
            self._send_json(
                {"devices": list_devices(), "backend": self.camera.snapshot()["backend"]}
            )
        elif path == "/api/serial/ports":
            self._send_json({"ports": list_serial_ports()})
        elif path == "/api/config":
            self._send_json(self.store.to_dict())
        elif path == "/api/midi/ports":
            self._send_json(
                {
                    "available": MidiSender.available(),
                    "ports": MidiSender.available_ports(),
                }
            )
        elif path == "/health":
            self._send_json({"ok": True, "version": __version__})
        else:
            self._send_body(404, "text/plain; charset=utf-8", b"not found\n")

    def do_POST(self) -> None:  # noqa: N802 - nome imposto da http.server
        path = self.path.split("?", 1)[0]
        if path != "/api/config":
            self._send_body(404, "text/plain; charset=utf-8", b"not found\n")
            return
        if not self._origin_allowed():
            # Una pagina web di un altro sito non deve poter cambiare la
            # configurazione del server sulla rete locale.
            self.close_connection = True
            self._send_error(403, "origine non consentita")
            return
        self._apply_config()

    def _origin_allowed(self) -> bool:
        """Accetta richieste senza Origin (curl, script) o same-origin."""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        host = self.headers.get("Host")
        if not host:
            return False
        return urlparse(origin).netloc.lower() == host.lower()

    # ----------------------------------------------------------- configurazione

    def _apply_config(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            # Senza una lunghezza valida non si sa quanti byte leggere: la
            # connessione va chiusa per non interpretare il corpo come una
            # richiesta successiva.
            self.close_connection = True
            self._send_error(400, "Content-Length non valido")
            return
        if length <= 0:
            self._send_error(400, "corpo della richiesta mancante")
            return
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            self._send_error(413, "corpo della richiesta troppo grande")
            return

        raw_body = self.rfile.read(length)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_error(400, "JSON non valido")
            return

        try:
            config = self.store.apply(payload)
        except ConfigError as exc:
            self._send_error(400, str(exc))
            return

        warning = self.router.apply_config()
        # Abilitazioni e parametri video si applicano subito, senza riavvio.
        self.hub.apply_config()
        log.info(
            "configurazione aggiornata: limiti %.4g..%.4g, uscita %s, "
            "sorgenti seriale=%s telecamera=%s attiva=%s",
            config.limits.min,
            config.limits.max,
            config.output.mode,
            "on" if config.sources.serial.enabled else "off",
            "on" if config.sources.camera.enabled else "off",
            config.sources.active,
        )

        # Gli altri client collegati devono vedere i nuovi limiti.
        self.reader.publish({"type": "config", "config": config.to_dict()})

        self._send_json({"config": config.to_dict(), "warning": warning})

    # --------------------------------------------------------------- risposte

    def _send_body(
        self,
        status: int,
        content_type: str,
        body: bytes,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_frame(self) -> None:
        """Fotogramma grigio grezzo: il browser lo dipinge in un canvas.

        Nessun codec da installare lato server: una JPEG richiederebbe una
        libreria, un PNG costerebbe piu' CPU di quanto serve a un'anteprima.
        """
        frame = self.camera.latest_frame()
        if frame is None:
            self._send_error(404, "nessun fotogramma disponibile")
            return
        self._send_body(
            200,
            "application/octet-stream",
            frame.gray,
            {
                "X-Frame-Width": str(frame.width),
                "X-Frame-Height": str(frame.height),
                "X-Frame-Seq": str(self.camera.frames),
            },
        )

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self._send_body(status, "application/json; charset=utf-8", body)

    def _send_error(self, status: int, message: str) -> None:
        self._send_json({"error": message}, status=status)

    def _send_index(self) -> None:
        try:
            body = INDEX_FILE.read_bytes()
        except OSError:
            log.error("frontend mancante: %s", INDEX_FILE)
            self._send_body(500, "text/plain; charset=utf-8", b"static/index.html mancante\n")
            return
        self._send_body(200, "text/html; charset=utf-8", body)

    # ------------------------------------------------------------------- SSE

    def _enrich(self, event: dict) -> dict:
        if event.get("type") in ("status", "camera", "sources"):
            return {
                **event,
                "config": self.store.to_dict(),
                "output": self.router.status(),
                "sources": self.hub.snapshot(),
            }
        return event

    def _stream(self) -> None:
        channel = self.reader.subscribe()
        try:
            # HTTP/1.0: nessun Content-Length, il corpo finisce alla chiusura,
            # che e' esattamente la semantica di uno stream SSE.
            self.protocol_version = "HTTP/1.0"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            self._emit(
                self._enrich({"type": "status", **self.reader.snapshot()})
            )
            self._emit(self._enrich({"type": "camera", **self.camera.snapshot()}))
            while True:
                try:
                    event = channel.get(timeout=KEEPALIVE_SECONDS)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                self._emit(self._enrich(event))
        except (BrokenPipeError, ConnectionResetError):
            log.debug("client SSE disconnesso")
        except OSError:
            log.debug("scrittura su socket fallita", exc_info=True)
        finally:
            self.reader.unsubscribe(channel)

    def _emit(self, event: dict) -> None:
        payload = json.dumps(event, separators=(",", ":"), ensure_ascii=False)
        frame = f"event: {event['type']}\ndata: {payload}\n\n".encode("utf-8")
        self.wfile.write(frame)
        self.wfile.flush()

    # ---------------------------------------------------------------- logging

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        log.debug("%s - %s", self.address_string(), format % args)


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        reader: Reader,
        store: ConfigStore,
        router: OutputRouter,
        camera: CameraCapture,
        hub: SourceHub,
    ) -> None:
        super().__init__(address, Handler)
        self.reader = reader
        self.store = store
        self.router = router
        self.camera = camera
        self.hub = hub


def create_server(
    host: str,
    port: int,
    reader: Reader,
    store: ConfigStore,
    router: OutputRouter,
    camera: CameraCapture,
    hub: SourceHub,
) -> DashboardServer:
    return DashboardServer((host, port), reader, store, router, camera, hub)
