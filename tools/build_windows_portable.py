#!/usr/bin/env python3
"""Assembla la versione portable per Windows (64 bit).

Produce una cartella autosufficiente e il suo ZIP:

    dist/ex540-portable-win64/
        avvia.bat          doppio clic e parte
        LEGGIMI.txt
        ex540/             il programma
        static/            la dashboard
        libs/              pyserial, python-rtmidi (+ opencv con --with-camera)
        python/            Python embedded (nessuna installazione)

Non serve Python sul PC di destinazione, ne' permessi di amministratore.

Uso:
    python3 tools/build_windows_portable.py
    python3 tools/build_windows_portable.py --with-camera

``--with-camera`` aggiunge opencv-python-headless e numpy (altri ~90 MB):
serve solo per leggere il display del multimetro con una webcam.

I download finiscono in build/ e restano in cache fra un'esecuzione e l'altra.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

# Python 3.12: e' l'ultima serie per cui esistono wheel precompilate di
# python-rtmidi per Windows (cp38..cp312).
PYTHON_VERSION = "3.12.10"
PYTHON_TAG = "cp312"

APPS = ["ex540", "static"]
FILES = ["README.md"]

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
DIST = ROOT / "dist"
BUNDLE_NAME = "ex540-portable-win64"

LAUNCHER = r"""@echo off
setlocal
chcp 65001 >nul
title ex540 - dashboard multimetro
cd /d "%~dp0"

echo.
echo   ex540 - dashboard multimetro
echo   il server gira in questa finestra: chiudila per fermarlo.
echo.

start "" python\python.exe -m ex540 --port 8000
timeout /t 2 /nobreak >nul
start "" "http://127.0.0.1:8000/"
timeout /t 3 /nobreak >nul
exit
"""

LEGGIMI = """ex540 - dashboard per multimetro wireless Extech EX540 / EX542
====================================================================

VERSIONE PORTABLE PER WINDOWS 64 BIT
Non serve installare niente: Python e le librerie sono dentro questa cartella.

AVVIO
  1. Estrai tutto lo ZIP in una cartella (es. C:\\ex540)
  2. Doppio clic su  avvia.bat
  3. Si apre una finestra nera (il server) e poi il browser

  Se il browser mostra "server non raggiungibile", aspetta 2 secondi e
  ricarica: il server si sta ancora avviando.

CHIUDERE
  Chiudi la finestra nera del server.

IL MULTIMETRO
  - Collega la chiavetta USB del ricevitore
  - Accendi il multimetro e tieni premuto BACKLIGHT per ~2 secondi,
    finche' non compare l'icona RF
  - Il LED sul ricevitore deve lampeggiare

  Serve il driver Silicon Labs CP210x. Windows 10/11 di solito lo installa
  da solo; se la porta non compare, scaricalo da:
  https://www.silabs.com/developers/usb-to-uart-bridge-vcp-drivers

  Nella scheda "Seriale RF" scegli la porta: "automatica (CP210x)" di solito
  basta; se compare piu' di un COM, scegli quello del convertitore (lo dice
  la descrizione "CP2102").

ACCESSO DALLA RETE
  All'avvio il server stampa gli indirizzi raggiungibili, ad esempio
    http://192.168.1.50:8000/
  Apri quell'indirizzo dal telefono o da un altro PC della stessa rete.

  Al primo avvio Windows chiedera' di autorizzare python.exe nel firewall:
  consenti l'accesso almeno alle reti private.

  La dashboard non ha password: usala su una rete fidata.

TELECAMERA (solo con la versione costruita con --with-camera)
  - Collega la webcam, meglio se fissata e perpendicolare al display
  - Nella dashboard, scheda "Telecamera", accendi l'interruttore
  - Trascina il riquadro giallo sull'area delle cifre del display
  - Campi "dispositivo": vuoto = prima webcam, oppure 0, 1, 2...
    (se il PC ha la webcam integrata, quella esterna puo' essere 1)
  - Il valore letto compare accanto all'anteprima, con l'affidabilita'
  - Se le cifre vengono lette male, regola "polarita'", "affidabilita'
    minima" e, se serve, la soglia nelle impostazioni della telecamera
  - Se la webcam non compare, controlla in Windows:
    Impostazioni > Privacy e sicurezza > Fotocamera > app desktop consentite

INVIO OSC / MIDI
  Il pannello in basso invia il valore normalizzato 0.0 - 1.0.
  - OSC: datagramma UDP all'IP e alla porta indicati
  - MIDI: control change su una porta MIDI locale. Su Windows le porte
    virtuali richiedono un driver dedicato (es. loopMIDI); senza una porta
    MIDI il pannello lo segnala.

CONFIGURAZIONE
  Le impostazioni vengono salvate in ex540-config.json, accanto ad avvia.bat.
  Puoi modificarlo a mano quando il programma e' spento, oppure dalla
  dashboard quando e' acceso.

  Se copi un ex540-config.json creato su Linux, prima di avviare correggi
  in sources.camera:
    - "device": "" (prima webcam) oppure 0, 1, 2...
    - "backend": "auto" (oppure "opencv")
    - "hardware": tutti null (i valori dipendono dal driver della webcam)

ALTRE OPZIONI
  Apri un terminale in questa cartella e usa:
    python\\python.exe -m ex540 --help
  Ad esempio per cambiare porta:
    python\\python.exe -m ex540 --port 8080
"""


def info(message: str) -> None:
    print(f"  {message}")


def download(url: str, destination: Path) -> Path:
    """Scarica in cache: se il file c'e' gia' non lo riscarica."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and destination.stat().st_size > 0:
        info(f"cache   {destination.name}")
        return destination
    info(f"scarico {destination.name}")
    with urllib.request.urlopen(url, timeout=120) as response:
        data = response.read()
    destination.write_bytes(data)
    return destination


def pypi_wheel(
    package: str,
    version: str | None,
    python_tag: str | None = None,
    pattern: str | None = None,
) -> str:
    """URL della wheel: la piu' specifica disponibile per la piattaforma.

    Con ``pattern`` si cerca una sottostringa nel nome del file, per le wheel
    che non dichiarano il tag cpXYY (opencv usa ``abi3``).
    """
    with urllib.request.urlopen(
        f"https://pypi.org/pypi/{package}/json", timeout=60
    ) as response:
        metadata = json.load(response)

    resolved = version or metadata["info"]["version"]
    candidates = [u for u in metadata["urls"] if u["filename"].endswith(".whl")]
    if resolved != metadata["info"]["version"]:
        with urllib.request.urlopen(
            f"https://pypi.org/pypi/{package}/{resolved}/json", timeout=60
        ) as response:
            candidates = [
                u for u in json.load(response)["urls"] if u["filename"].endswith(".whl")
            ]

    if pattern is not None:
        for url in candidates:
            if pattern in url["filename"]:
                return url["url"]
    elif python_tag is None:
        for url in candidates:
            if "py3-none-any" in url["filename"] or "py2.py3-none-any" in url["filename"]:
                return url["url"]
    else:
        for url in candidates:
            name = url["filename"]
            if python_tag in name and "win_amd64" in name:
                return url["url"]

    raise SystemExit(f"nessuna wheel adatta per {package} {resolved} ({python_tag})")


def unpack_into_wheel_dir(wheel: Path, destination: Path) -> list[str]:
    """Estrae una wheel in una cartella di librerie, scartando i dist-info."""
    extracted: list[str] = []
    with zipfile.ZipFile(wheel) as archive:
        for member in archive.namelist():
            if ".dist-info/" in member or member.endswith("/"):
                continue
            target = destination / member
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, open(target, "wb") as handle:
                shutil.copyfileobj(source, handle)
            extracted.append(member)
    return extracted


def build(clean: bool, with_camera: bool = False) -> int:
    bundle = DIST / BUNDLE_NAME
    if clean and bundle.exists():
        shutil.rmtree(bundle)
    if bundle.exists():
        shutil.rmtree(bundle)
    bundle.mkdir(parents=True)

    # ---------------------------------------------------------- Python embedded
    python_zip = download(
        f"https://www.python.org/ftp/python/{PYTHON_VERSION}/"
        f"python-{PYTHON_VERSION}-embed-amd64.zip",
        BUILD / f"python-{PYTHON_VERSION}-embed-amd64.zip",
    )
    python_dir = bundle / "python"
    python_dir.mkdir()
    with zipfile.ZipFile(python_zip) as archive:
        archive.extractall(python_dir)
    info(f"Python {PYTHON_VERSION} estratto in python/")

    # ------------------------------------------------------------- dipendenze
    libs = bundle / "libs"
    libs.mkdir()

    pyserial = download(pypi_wheel("pyserial", None), BUILD / "pyserial.whl")
    unpack_into_wheel_dir(pyserial, libs)
    info("pyserial installato in libs/")

    rtmidi = download(
        pypi_wheel("python-rtmidi", None, PYTHON_TAG),
        BUILD / f"python_rtmidi-{PYTHON_TAG}.whl",
    )
    unpack_into_wheel_dir(rtmidi, libs)
    info("python-rtmidi installato in libs/ (MIDI)")

    # La wheel di numpy porta con se' il runtime C++ di Visual Studio
    # (rinominato da delvewheel): lo si riusa come MSVCP140.dll, altrimenti
    # il backend MIDI non si carica su un Windows senza ridistribuibile VC++.
    numpy_wheel = download(
        pypi_wheel("numpy", None, PYTHON_TAG),
        BUILD / f"numpy-{PYTHON_TAG}-win_amd64.whl",
    )

    if with_camera:
        unpack_into_wheel_dir(numpy_wheel, libs)
        info("numpy installato in libs/ (telecamera)")

        opencv = download(
            pypi_wheel("opencv-python-headless", None, pattern="win_amd64"),
            BUILD / "opencv_python_headless-win_amd64.whl",
        )
        unpack_into_wheel_dir(opencv, libs)
        info("opencv installato in libs/ (telecamera)")

    install_msvc_runtime(bundle, numpy_wheel)
    info("runtime MSVCP140 aggiunto (MIDI senza ridistribuibile VC++)")

    # ------------------------------------------------------- percorso di ricerca
    # Con un file ._pth presente Python gira in modalita' isolata: sys.path e'
    # esattamente quello elencato qui, quindi vanno dichiarati tutti i percorsi.
    pth = python_dir / f"python{''.join(PYTHON_VERSION.split('.')[:2])}._pth"
    stdlib_zip = f"python{''.join(PYTHON_VERSION.split('.')[:2])}.zip"
    pth.write_text(
        "\n".join([stdlib_zip, ".", "..\\libs", "..\\"]) + "\n", encoding="utf-8"
    )
    info(f"sys.path impostato in {pth.name}")

    # ------------------------------------------------------------------ codice
    for package in APPS:
        shutil.copytree(ROOT / package, bundle / package,
                        ignore=shutil.ignore_patterns("__pycache__"))
    for name in FILES:
        shutil.copy2(ROOT / name, bundle / name)
    info("programma e dashboard copiati")

    (bundle / "avvia.bat").write_text(LAUNCHER.replace("\n", "\r\n"), encoding="utf-8")
    (bundle / "LEGGIMI.txt").write_text(LEGGIMI.replace("\n", "\r\n"), encoding="utf-8")

    # ------------------------------------------------------------------- verifica
    problems = verify(bundle, python_dir, with_camera)
    if problems:
        for problem in problems:
            print(f"  ERRORE  {problem}")
        return 1
    info("verifica struttura: ok")

    # ---------------------------------------------------------------------- zip
    archive_path = DIST / f"{BUNDLE_NAME}.zip"
    if archive_path.exists():
        archive_path.unlink()
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in sorted(bundle.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(bundle.parent))

    size = archive_path.stat().st_size / 1_048_576
    print()
    info(f"cartella  {bundle}")
    info(f"archivio  {archive_path}  ({size:.1f} MB)")
    return 0


def install_msvc_runtime(bundle: Path, numpy_wheel: Path) -> None:
    """Aggiunge MSVCP140.dll accanto a python.exe e al backend MIDI.

    La copia arriva dalla wheel numpy (delvewheel la rinomina con un hash):
    cosi' il pacchetto non dipende dal ridistribuibile Visual C++ installato
    sul PC di destinazione. Il runtime e' ridistribuibile con l'applicazione.
    """
    with zipfile.ZipFile(numpy_wheel) as archive:
        member = next(
            (
                name
                for name in archive.namelist()
                if name.startswith("numpy.libs/msvcp140-") and name.endswith(".dll")
            ),
            None,
        )
        if member is None:
            raise SystemExit("la wheel numpy non contiene msvcp140: aggiorna il builder")
        data = archive.read(member)

    for destination in (
        bundle / "python" / "MSVCP140.dll",
        bundle / "libs" / "rtmidi" / "MSVCP140.dll",
    ):
        destination.write_bytes(data)


def verify(bundle: Path, python_dir: Path, with_camera: bool = False) -> list[str]:
    problems: list[str] = []

    required = [
        bundle / "avvia.bat",
        bundle / "LEGGIMI.txt",
        bundle / "python" / "python.exe",
        bundle / "ex540" / "__main__.py",
        bundle / "static" / "index.html",
        bundle / "libs" / "serial" / "__init__.py",
    ]
    for path in required:
        if not path.exists():
            problems.append(f"manca {path.relative_to(bundle)}")

    # il backend MIDI deve essere la .pyd compilata per cp312/win_amd64
    midi = list((bundle / "libs" / "rtmidi").glob("_rtmidi*.pyd"))
    if not midi:
        problems.append("manca il backend MIDI (_rtmidi*.pyd)")
    elif "cp312" not in midi[0].name or "win_amd64" not in midi[0].name:
        problems.append(f"backend MIDI non adatto: {midi[0].name}")

    # il runtime C++ serve a _rtmidi*.pyd: non e' incluso nel Python embedded.
    if not (bundle / "python" / "MSVCP140.dll").exists():
        problems.append("manca MSVCP140.dll (richiesto dal backend MIDI)")

    if with_camera:
        # numpy e opencv: senza le due estensioni compilate la telecamera non
        # parte e il motivo sarebbe poco leggibile a runtime.
        if not (bundle / "libs" / "numpy" / "__init__.py").exists():
            problems.append("manca numpy (richiesto dalla telecamera)")
        if not list((bundle / "libs" / "cv2").glob("*.pyd")):
            problems.append("manca il backend video di opencv (cv2*.pyd)")

    # i moduli della stdlib che usiamo devono stare nel pythonXY.zip.
    # La distribuzione embedded contiene solo file .pyc compilati.
    stdlib = next(python_dir.glob("python3*.zip"), None)
    if stdlib is None:
        problems.append("manca la libreria standard (pythonXY.zip)")
    else:
        with zipfile.ZipFile(stdlib) as archive:
            names = set(archive.namelist())
        required_modules = [
            "http/server.pyc",      # il server HTTP
            "http/__init__.pyc",
            "socketserver.pyc",
            "selectors.pyc",
            "json/__init__.pyc",
            "email/parser.pyc",     # importato da http.server
            "email/utils.pyc",
            "urllib/parse.pyc",
            "threading.pyc",
            "dataclasses.pyc",
            "queue.pyc",
            "struct.pyc",
            "socket.pyc",
            "pathlib.pyc",
            "tempfile.pyc",
            "logging/__init__.pyc",
            "argparse.pyc",
        ]
        for module in required_modules:
            if module not in names:
                problems.append(f"modulo standard assente: {module}")

    # il file ._pth deve elencare stdlib, librerie e cartella dell'applicazione
    pth_files = list(python_dir.glob("python3*._pth"))
    if not pth_files:
        problems.append("manca il file ._pth")
    else:
        entries = pth_files[0].read_text(encoding="utf-8").split()
        for entry in ("..\\libs", "..\\"):
            if entry not in entries:
                problems.append(f"{pth_files[0].name}: manca '{entry}'")

    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-clean", action="store_true",
                        help="non ricreare la cartella da zero")
    parser.add_argument("--with-camera", action="store_true",
                        help="includi opencv e numpy per la lettura del display via webcam")
    args = parser.parse_args(argv)

    if sys.platform.startswith("win"):
        print("  nota: lo script funziona anche su Windows, ma il risultato")
        print("        e' identico: e' solo assemblaggio di file.")
    return build(clean=not args.no_clean, with_camera=args.with_camera)


if __name__ == "__main__":
    sys.exit(main())
