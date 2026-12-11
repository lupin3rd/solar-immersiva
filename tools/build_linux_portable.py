#!/usr/bin/env python3
"""Assembla la versione portable per Linux (stessa architettura del build).

Produce una cartella autosufficiente e il suo tar.gz:

    dist/ex540-portable-linux-x86_64/
        avvia.sh          avvio rapido
        LEGGIMI.txt
        ex540/            programma + runtime Python (PyInstaller onedir)

Non serve Python sul computer di destinazione. Per la telecamera serve
``ffmpeg`` nel PATH, a meno di costruire con ``--with-camera`` (opencv
incluso nel bundle). La porta seriale richiede i permessi del gruppo
``dialout``/``plugdev``, come nell'avvio da sorgenti.

Uso:
    .venv/bin/pip install pyinstaller
    python3 tools/build_linux_portable.py
    python3 tools/build_linux_portable.py --with-camera
    python3 tools/build_linux_portable.py --with-midi
    python3 tools/build_linux_portable.py --with-camera --with-midi

Il bundle e' legato all'architettura e alla glibc della macchina di build:
costruiscilo su una distribuzione uguale o piu' vecchia di quella di
destinazione (es. x86_64, glibc >= 2.35 se costruito su Ubuntu 22.04).
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import platform
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build" / "linux-portable"
DIST = ROOT / "dist"
APP_NAME = "ex540"
ENTRY = ROOT / "tools" / "linux_entry.py"

LAUNCHER = """#!/usr/bin/env bash
# Avvio della dashboard ex540.
#   ./avvia.sh                     porta 8000
#   PORT=8099 ./avvia.sh           porta diversa
#   ./avvia.sh --camera /dev/video2   forza la webcam
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
PORT="${PORT:-8000}"
exec ./ex540/ex540 --port "$PORT" "$@"
"""

LEGGIMI = """ex540 - dashboard per multimetro wireless Extech EX540 / EX542
====================================================================

VERSIONE PORTABLE PER LINUX (stessa architettura della macchina di build)
Python e pyserial sono dentro questa cartella: non serve installare Python
ne' usare pip.

AVVIO
  1. Estrai il tar.gz dove vuoi (es. /opt/ex540)
  2. cd /opt/ex540
  3. ./avvia.sh
  4. Apri http://127.0.0.1:8000/ (o l'indirizzo di rete stampato all'avvio)

  Se avvia.sh non e' eseguibile:  chmod +x avvia.sh

  Il server gira nel terminale: chiudilo con Ctrl+C per fermarlo.
  Il file ex540-config.json viene creato accanto ad avvia.sh quando applichi
  le impostazioni dalla dashboard. Se hai gia' una configurazione, copiala
  qui prima di avviare.

PRIMA DI AVVIARE
  - Il bundle richiede una glibc uguale o piu' recente di quella della
    macchina su cui e' stato costruito (vedi note di build).
  - Telecamera: serve ffmpeg nel PATH
        sudo apt install ffmpeg
    (se il bundle e' stato costruito con --with-camera, opencv e' incluso
    e ffmpeg non serve)
  - Ricevitore seriale: l'utente deve poter aprire /dev/ttyUSB0
        sudo usermod -aG dialout "$USER"     # poi esci e rientra
  - Se la webcam non e' /dev/video0, indicala:
        ./avvia.sh --camera /dev/video2
    oppure scegli il dispositivo nella scheda Telecamera e premi Applica.

IL MULTIMETRO
  - Collega la chiavetta USB del ricevitore
  - Accendi il multimetro e tieni premuto BACKLIGHT per ~2 secondi,
    finche' non compare l'icona RF
  - Il LED sul ricevitore deve lampeggiare

TELECAMERA
  - Collega la webcam, meglio se fissata e perpendicolare al display
  - Nella dashboard, scheda "Telecamera", accendi l'interruttore
  - Trascina il riquadro giallo sull'area delle cifre del display
  - Il punto decimale viene segnato in verde; se manca, allarga il riquadro

ACCESSO DALLA RETE
  All'avvio il server stampa gli indirizzi raggiungibili, ad esempio
    http://192.168.1.50:8000/
  Se serve aprire la porta:
    sudo ufw allow 8000/tcp
  La dashboard non ha password: usala su una rete fidata.

INVIO OSC / MIDI
  Il pannello in basso invia il valore normalizzato 0.0 - 1.0.
  - OSC: datagramma UDP all'IP e alla porta indicati
  - MIDI: control change su una porta MIDI locale; serve ALSA e, per le
    porte virtuali, un demone come snd-virmidi/loopMIDI equivalente.
    Con il bundle costruito con --with-midi il modulo rtmidi e' incluso.

CONFIGURAZIONE
  ex540-config.json, accanto ad avvia.sh, contiene limiti, sorgenti,
  correzioni immagine e uscita. Puoi modificarlo a mano quando il
  programma e' spento, oppure dalla dashboard quando e' acceso.

ALTRE OPZIONI
  ./avvia.sh --help
  ./avvia.sh --port 8080 --camera /dev/video2
"""


def info(message: str) -> None:
    print(f"  {message}")


def has_module(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def build(args: argparse.Namespace) -> tuple[Path, Path]:
    if not has_module("PyInstaller"):
        raise SystemExit(
            "PyInstaller non installato:\n"
            f"  {sys.executable} -m pip install pyinstaller"
        )

    hidden = ["serial", "serial.tools.list_ports"]
    if args.with_camera:
        for module in ("cv2", "numpy"):
            if not has_module(module):
                raise SystemExit(
                    f"{module} non installato: costruisci con\n"
                    f"  {sys.executable} -m pip install opencv-python-headless"
                )
        hidden += ["cv2", "numpy"]
    if args.with_midi:
        if not has_module("rtmidi"):
            raise SystemExit(
                "rtmidi non installato: costruisci con\n"
                f"  {sys.executable} -m pip install python-rtmidi"
            )
        hidden.append("rtmidi")

    arch = (platform.machine() or "x86_64").lower()
    bundle_name = f"ex540-portable-linux-{arch}"
    stage = DIST / bundle_name
    archive = DIST / f"{bundle_name}.tar.gz"

    if BUILD.exists():
        shutil.rmtree(BUILD)
    if stage.exists():
        shutil.rmtree(stage)
    BUILD.mkdir(parents=True)
    DIST.mkdir(exist_ok=True)

    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--name",
        APP_NAME,
        "--distpath",
        str(BUILD / "pyinstaller-dist"),
        "--workpath",
        str(BUILD / "pyinstaller-work"),
        "--specpath",
        str(BUILD),
        "--paths",
        str(ROOT),
        "--add-data",
        f"{ROOT / 'static'}{os.pathsep}static",
        "--log-level",
        "WARN",
    ]
    for module in hidden:
        command += ["--hidden-import", module]
    command.append(str(ENTRY))

    info(f"PyInstaller con {sys.executable}")
    subprocess.run(command, cwd=ROOT, check=True)

    stage.mkdir(parents=True)
    shutil.copytree(BUILD / "pyinstaller-dist" / APP_NAME, stage / APP_NAME)

    launcher = stage / "avvia.sh"
    launcher.write_text(LAUNCHER, encoding="utf-8")
    launcher.chmod(0o755)
    (stage / "LEGGIMI.txt").write_text(LEGGIMI, encoding="utf-8")

    with tarfile.open(archive, "w:gz") as tar:
        tar.add(stage, arcname=bundle_name)
    return stage, archive


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Costruisce il bundle portable Linux di ex540."
    )
    parser.add_argument(
        "--with-camera",
        action="store_true",
        help="include opencv+numpy nel bundle (telecamera senza ffmpeg di sistema)",
    )
    parser.add_argument(
        "--with-midi",
        action="store_true",
        help="include python-rtmidi nel bundle",
    )
    args = parser.parse_args()

    stage, archive = build(args)
    size_mb = archive.stat().st_size / (1024 * 1024)
    print()
    info(f"cartella   {stage.relative_to(ROOT)}")
    info(f"archivio   {archive.relative_to(ROOT)}  ({size_mb:.1f} MB)")
    info("sulla macchina di destinazione: tar xzf ... && cd "
         f"{stage.name} && ./avvia.sh")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
