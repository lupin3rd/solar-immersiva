"""Avvio: ``python3 -m ex540``."""

from __future__ import annotations

import argparse
import logging
import socket
import sys
from pathlib import Path

from . import __version__
from .camera import CameraCapture
from .config import ConfigStore
from .output import OutputRouter
from .reader import Reader
from .server import create_server
from .sources import SourceHub

log = logging.getLogger("ex540")

DEFAULT_CONFIG_NAME = "ex540-config.json"


def local_addresses() -> list[str]:
    """Indirizzi IPv4 di questa macchina, per stampare URL raggiungibili."""
    addresses: list[str] = []
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # Non manda nulla: serve solo al kernel per scegliere l'interfaccia.
        probe.connect(("8.8.8.8", 80))
        addresses.append(probe.getsockname()[0])
    except OSError:
        pass
    finally:
        probe.close()

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            address = info[4][0]
            if address not in addresses:
                addresses.append(address)
    except OSError:
        pass

    return [address for address in addresses if not address.startswith("127.")]


def apply_cli_overrides(store: ConfigStore, args: argparse.Namespace) -> None:
    """Applica gli override da riga di comando alla configurazione in memoria.

    Non vengono scritti sul file: valgono per questa esecuzione. Metterli nella
    configurazione in memoria evita che ``SourceHub.apply_config`` li sovrascriva
    con i valori letti dal file poco dopo l'avvio.
    """
    if args.camera is not None:
        store.get().sources.camera.device = args.camera
    if args.serial is not None:
        store.get().sources.serial.port = args.serial


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ex540",
        description="Dashboard web per multimetro wireless Extech EX540/EX542.",
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="interfaccia di ascolto (default: 0.0.0.0, tutta la rete locale)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="porta HTTP (default: 8000)",
    )
    parser.add_argument(
        "--serial",
        default=None,
        help="porta seriale del ricevitore (default: autodetect per VID/PID)",
    )
    parser.add_argument(
        "--camera",
        default=None,
        help="webcam puntata sul display (default: quella in configurazione)",
    )
    parser.add_argument(
        "--config",
        default=DEFAULT_CONFIG_NAME,
        help=f"file di configurazione JSON (default: {DEFAULT_CONFIG_NAME})",
    )
    parser.add_argument(
        "--stale-after",
        type=float,
        default=2.5,
        metavar="SECONDI",
        help="dopo quanti secondi senza frame la UI torna in attesa (default: 2.5)",
    )
    parser.add_argument(
        "--log-level",
        default="info",
        choices=["debug", "info", "warning", "error"],
        help="verbosita' dei log (default: info)",
    )
    parser.add_argument("--version", action="version", version=f"ex540 {__version__}")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper()),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    store = ConfigStore(Path(args.config))
    apply_cli_overrides(store, args)

    router = OutputRouter(store=store)
    reader = Reader(
        port=store.get().sources.serial.port,
        stale_after=args.stale_after,
    )
    camera = CameraCapture(store=store)

    # Il bus SSE e' quello del reader: seriale, telecamera e invio pubblicano
    # tutti sullo stesso canale, cosi' la UI vede un flusso solo.
    hub = SourceHub(store, reader, camera, router, publish=reader.publish)
    reader.set_reading_hook(hub.on_serial)
    camera.set_reading_hook(hub.on_camera)
    camera.set_event_sink(reader.publish)
    router.set_event_sink(reader.publish)

    try:
        server = create_server(
            args.host, args.port, reader, store, router, camera, hub
        )
    except OSError as exc:
        log.error("impossibile aprire %s:%s - %s", args.host, args.port, exc)
        return 1

    midi_warning = router.apply_config()
    router.start()
    hub.apply_config()
    hub.start()

    print()
    print(f"  ex540 {__version__} - dashboard multimetro")
    print(f"  in ascolto su {args.host}:{args.port}")
    print()
    print(f"    locale    http://127.0.0.1:{args.port}/")
    for address in local_addresses():
        print(f"    rete      http://{address}:{args.port}/")
    print()
    sources = store.get().sources
    print(f"  configurazione  {store.path}")
    print(f"  uscita dati     {store.get().output.mode}")
    print(
        "  sorgenti        "
        f"seriale {'on' if sources.serial.enabled else 'off'}, "
        f"telecamera {'on' if sources.camera.enabled else 'off'} "
        f"(attiva: {sources.active})"
    )
    if midi_warning:
        print(f"    attenzione: {midi_warning}")
    print()
    print("  Sul multimetro: tieni premuto BACKLIGHT ~2 s (compare l'icona RF).")
    print("  Ctrl+C per uscire.")
    print()

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nchiusura...")
    finally:
        server.shutdown()
        server.server_close()
        hub.stop()
        router.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
