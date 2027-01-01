#!/usr/bin/env bash
# Avvio della dashboard Ex540 (multimetro RF seriale + webcam sul display).
#
#   ./run.sh                       # rileva tutto e parte su 0.0.0.0:8000
#   PORT=8099 ./run.sh             # porta HTTP diversa
#   CAMERA=/dev/video4 ./run.sh    # forza la webcam
#   ./run.sh --log-level debug     # argomenti extra passati a ex540
#
# Variabili d'ambiente riconosciute:
#   PORT (8000)   HOST (0.0.0.0)   CAMERA (autodetect)   SERIAL (autodetect)
#   CONFIG (ex540-config.json)     LOG_LEVEL (info)      VENV (.venv)
#
# Non serve sudo: lo script prepara il venv da solo. Se la porta seriale non è
# accessibile stampa il comando da eseguire una volta sola come amministratore.

set -Eeuo pipefail

cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"

PORT="${PORT:-8000}"
HOST="${HOST:-0.0.0.0}"
LOG_LEVEL="${LOG_LEVEL:-info}"
CONFIG="${CONFIG:-ex540-config.json}"
VENV="${VENV:-.venv}"
CAMERA="${CAMERA:-}"
SERIAL="${SERIAL:-}"

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
note() { printf '  %s\n' "$*"; }
warn() { printf '\033[33m  ! %s\033[0m\n' "$*" >&2; }
die()  { printf '\033[31m  x %s\033[0m\n' "$*" >&2; exit 1; }

# ------------------------------------------------------------------ interprete
bold "ex540 - preparazione ambiente"
command -v python3 >/dev/null 2>&1 || die "python3 non trovato nel PATH"
PY_BASE="$(command -v python3)"
note "python di sistema   $("$PY_BASE" -V 2>&1)  ($PY_BASE)"

# ----------------------------------------------------------------- venv + deps
PY="$VENV/bin/python"
if [ ! -x "$PY" ]; then
  note "creo il venv in $VENV"
  "$PY_BASE" -m venv "$VENV" || die "creazione del venv fallita (serve python3-venv)"
fi

if ! "$PY" -c 'import serial' >/dev/null 2>&1; then
  note "installo le dipendenze da requirements.txt"
  "$PY" -m pip install --quiet --disable-pip-version-check -r requirements.txt \
    || die "pip install fallito (rete assente?)"
fi
note "pyserial            $("$PY" -c 'import serial; print(serial.__version__)')"

# Backend video: opencv è opzionale, in mancanza si usa ffmpeg.
BACKEND="auto"
if "$PY" -c 'import cv2' >/dev/null 2>&1; then
  note "openCV              presente (backend opencv)"
elif command -v ffmpeg >/dev/null 2>&1; then
  BACKEND="ffmpeg"
  note "openCV              assente, uso ffmpeg ($(command -v ffmpeg))"
else
  BACKEND="auto"
  warn "nessun backend video (ffmpeg/opencv): la sorgente telecamera non sara' disponibile"
  warn "per usarla installa ffmpeg oppure opencv-python-headless"
fi

# ------------------------------------------------------------------- webcam
# /dev/videoN con index 1 sono nodi di metadati, non di cattura.
camera_name() {
  cat "/sys/class/video4linux/${1##*/}/name" 2>/dev/null || echo "sconosciuta"
}
camera_index() {
  cat "/sys/class/video4linux/${1##*/}/index" 2>/dev/null || echo 0
}

detect_camera() {
  local node name idx fallback=""
  for node in /dev/video*; do
    [ -e "$node" ] || continue
    [ "$(camera_index "$node")" = "0" ] || continue
    name="$(camera_name "$node")"
    # Una webcam USB esterna è quella che non è la integrata del portatile.
    case "${name,,}" in
      *integrated*|*laptop*|*"ir camera"*|*"front camera"*) ;;
      *) echo "$node"; return 0 ;;
    esac
    [ -n "$fallback" ] || fallback="$node"
  done
  [ -n "$fallback" ] && { echo "$fallback"; return 0; }
  return 1
}

if [ -z "$CAMERA" ]; then
  CAMERA="$(detect_camera || true)"
fi
if [ -z "$CAMERA" ]; then
  warn "nessuna webcam trovata: la sorgente telecamera restera' spenta"
else
  note "webcam              $CAMERA  ($(camera_name "$CAMERA"))"
fi

# ------------------------------------------------------------- porta seriale
# Il ricevitore RF è un convertitore CP2102 (10c4:ea60).
SERIAL_OK=0
if [ -z "$SERIAL" ]; then
  for node in /dev/ttyUSB*; do
    [ -e "$node" ] || continue
    SERIAL="$node"
    break
  done
fi

if [ -n "$SERIAL" ]; then
  if [ -r "$SERIAL" ] && [ -w "$SERIAL" ]; then
    SERIAL_OK=1
    note "multimetro          $SERIAL (accesso consentito)"
  else
    note "multimetro          $SERIAL (presente, ma senza permessi)"
  fi
else
  warn "ricevitore seriale non trovato (multimetro spento o cavo scollegato)"
fi

if [ "$SERIAL_OK" = "0" ] && [ -n "$SERIAL" ]; then
  GROUP="$(stat -c '%G' "$SERIAL" 2>/dev/null || echo plugdev)"
  warn "la porta seriale non è accessibile da $(id -un)."
  warn "esegui una volta, poi rientra nella sessione:"
  warn "    sudo usermod -aG $GROUP $(id -un)"
  warn "la dashboard parte lo stesso: la sorgente seriale restera' in errore."
fi

# --------------------------------------------------------------- file config
# Creato solo se manca: le modifiche fatte dalla UI non vengono mai sovrascritte.
if [ -f "$CONFIG" ]; then
  note "configurazione      $CONFIG (esistente, non toccata)"
elif [ -n "$CAMERA" ]; then
  note "configurazione      $CONFIG (nuovo, telecamera abilitata su $CAMERA)"
  CAMERA_ENV="$CAMERA" CONFIG_ENV="$CONFIG" BACKEND_ENV="$BACKEND" "$PY" - <<'PY'
import json, os
config = {
    "limits": {"min": 0.0, "max": 20.0},
    "sources": {
        "active": "serial",
        "fallback": True,
        "fallback_after": 2.5,
        "fuse": True,
        "match_tolerance": 0.5,
        "auto_scale": True,
        "serial": {"enabled": True},
        "camera": {
            "enabled": True,
            "backend": os.environ["BACKEND_ENV"],
            "device": os.environ["CAMERA_ENV"],
        },
    },
}
with open(os.environ["CONFIG_ENV"], "w", encoding="utf-8") as handle:
    json.dump(config, handle, indent=2, ensure_ascii=False)
    handle.write("\n")
PY
else
  note "configurazione      $CONFIG (nuovo, solo sorgente seriale)"
fi

# -------------------------------------------------------------------- avvio
ARGS=(--host "$HOST" --port "$PORT" --config "$CONFIG" --log-level "$LOG_LEVEL")
[ -n "$CAMERA" ] && ARGS+=(--camera "$CAMERA")
[ -n "$SERIAL" ] && ARGS+=(--serial "$SERIAL")

bold "ex540 - avvio"
note "eseguo: $PY -m ex540 ${ARGS[*]} $*"
echo
exec "$PY" -m ex540 "${ARGS[@]}" "$@"
