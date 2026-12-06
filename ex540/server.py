"""Server HTTP minimale: dashboard statica, stream SSE, API di configurazione.

Solo libreria standard. L'API di configurazione esiste perche' l'invio OSC/MIDI
lo fa il server: il browser non puo' spedire datagrammi UDP ne' pilotare porte
MIDI locali.
"""

from __future__ import annotations

import json
import logging
import queue
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import __version__
from .config import ConfigError, ConfigStore
from .output import MidiSender, OutputRouter
from .reader import Reader

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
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
                }
            )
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
        if path == "/api/config":
            self._apply_config()
        else:
            self._send_body(404, "text/plain; charset=utf-8", b"not found\n")

    # ----------------------------------------------------------- configurazione

    def _apply_config(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send_error(400, "Content-Length non valido")
            return
        if length <= 0:
            self._send_error(400, "corpo della richiesta mancante")
            return
        if length > MAX_BODY_BYTES:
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
        log.info(
            "configurazione aggiornata: limiti %.4g..%.4g, uscita %s",
            config.limits.min,
            config.limits.max,
            config.output.mode,
        )

        # Gli altri client collegati devono vedere i nuovi limiti.
        self.reader.publish({"type": "config", "config": config.to_dict()})

        self._send_json({"config": config.to_dict(), "warning": warning})

    # --------------------------------------------------------------- risposte

    def _send_body(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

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
        if event.get("type") == "status":
            return {
                **event,
                "config": self.store.to_dict(),
                "output": self.router.status(),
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
    ) -> None:
        super().__init__(address, Handler)
        self.reader = reader
        self.store = store
        self.router = router


def create_server(
    host: str, port: int, reader: Reader, store: ConfigStore, router: OutputRouter
) -> DashboardServer:
    return DashboardServer((host, port), reader, store, router)
