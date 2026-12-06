"""Protocollo del multimetro wireless Extech EX540 / EX542.

Il ricevitore USB (CP2102) si presenta come porta seriale a **2400 bps 8N1**
e trasmette un campione al secondo.

Ogni campione e' una sequenza di 14 byte. Il nibble alto di ogni byte porta il
proprio indice + 1, quindi il flusso e' auto-sincronizzante: si riaggancia da
solo anche dopo una perdita di byte.

    byte     0    1    2    3    4    5    6    7    8    9   10   11   12   13
    nibble  1x   2x   3x   4x   5x   6x   7x   8x   9x   ax   bx   cx   dx   ex
    campo    0    0   |------ valore ------|  f    r    m    s    g    0   |-LRC-|

    f  = flag:  bit0 segno negativo, bit3 misura +DC
    r  = bit0-2 range, bit3 valore letto dalla memoria del datalogger
    m  = modo (secondario)
    s  = funzione (posizione del selettore rotativo)
    g  = flag:  bit0 PEAK, bit1 manual-range, bit2 REL, bit3 HOLD

Scala e unita' di misura si ricavano dalla tripletta (funzione, modo, range).
Il chip di misura e' un CyrusTek ES51966.

Fonti: ex540-1.1.c (SourceForge, progetto "ex540") e manuale Extech EX542
v1.5 sez. "PC WIRELESS COMMUNICATION".
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator, Sequence

FRAME_LEN = 14

#: Numero di cifre dopo la virgola -> (decimals, unita').
#: Tutti gli esponenti del protocollo sono potenze di dieci, quindi si memorizza
#: il numero di decimali invece del fattore, ed il valore si calcola con una
#: divisione intera: niente errori di arrotondamento in virgola mobile.
SETTINGS: dict[tuple[int, int, int], tuple[int, str]] = {}


def _add(function: int, mode: int, range_: int, decimals: int, unit: str) -> None:
    SETTINGS[(function, mode, range_)] = (decimals, unit)


# funzione 0 - tensione AC
_add(0, 0, 1, 4, "V AC")
_add(0, 0, 2, 3, "V AC")
_add(0, 0, 3, 2, "V AC")
_add(0, 0, 4, 1, "V AC")
_add(0, 1, 0, 3, "Hz")
_add(0, 1, 1, 2, "Hz")
_add(0, 1, 2, 4, "kHz")
_add(0, 1, 3, 3, "kHz")
_add(0, 1, 4, 2, "kHz")
_add(0, 1, 5, 4, "MHz")
_add(0, 1, 6, 3, "MHz")
_add(0, 1, 7, 2, "MHz")
_add(0, 2, 0, 2, "%")
_add(0, 2, 1, 2, "%")
_add(0, 2, 2, 2, "%")

# funzione 1 - tensione DC
_add(1, 0, 1, 4, "V DC")
_add(1, 0, 2, 3, "V DC")
_add(1, 0, 3, 2, "V DC")
_add(1, 0, 4, 1, "V DC")

# funzione 2 - frequenza
_add(2, 0, 0, 3, "Hz")
_add(2, 0, 1, 2, "Hz")
_add(2, 0, 2, 4, "kHz")
_add(2, 0, 3, 3, "kHz")
_add(2, 0, 4, 2, "kHz")
_add(2, 0, 5, 4, "MHz")
_add(2, 0, 6, 3, "MHz")
_add(2, 0, 7, 2, "MHz")
_add(2, 1, 0, 2, "%")

# funzione 3 - resistenza / diodo / continuita' / capacita'
_add(3, 0, 0, 2, "\u03a9")
_add(3, 0, 1, 4, "k\u03a9")
_add(3, 0, 2, 3, "k\u03a9")
_add(3, 0, 3, 2, "k\u03a9")
_add(3, 0, 4, 4, "M\u03a9")
_add(3, 0, 5, 3, "M\u03a9")
_add(3, 1, 0, 4, "V")
_add(3, 2, 0, 2, "\u03a9")
_add(3, 3, 1, 3, "nF")
_add(3, 3, 2, 2, "nF")
_add(3, 3, 3, 4, "\u00b5F")
_add(3, 3, 4, 3, "\u00b5F")
_add(3, 3, 5, 2, "\u00b5F")
_add(3, 3, 6, 1, "\u00b5F")
_add(3, 3, 7, 3, "mF")

# funzione 4 - temperatura
_add(4, 0, 0, 1, "\u00b0C")
_add(4, 1, 0, 1, "\u00b0F")

# funzione 5 - 10 A
_add(5, 0, 1, 3, "A DC")
_add(5, 1, 1, 3, "A AC")

# funzione 6 - mA
_add(6, 0, 0, 3, "mA DC")
_add(6, 0, 1, 2, "mA DC")
_add(6, 1, 0, 3, "mA AC")
_add(6, 1, 1, 2, "mA AC")

# funzione 7 - 4~20 mA / %
_add(7, 0, 0, 2, "%")

# funzione 8 - uA
_add(8, 0, 0, 2, "\u00b5A DC")
_add(8, 0, 1, 1, "\u00b5A DC")
_add(8, 1, 0, 2, "\u00b5A AC")
_add(8, 1, 1, 1, "\u00b5A AC")

# funzione 9 - 400 mV
_add(9, 0, 0, 2, "mV DC")
_add(9, 1, 0, 2, "mV AC")

#: Il display e' a 40.000 conteggi: oltre questo valore la misura e' in overflow.
#: Soglia dedotta dalla documentazione del chip, non verificata sul campo.
OVERLOAD_RAW = 40000

#: Flag del byte 6.
FLAG_NEGATIVE = 0x1
FLAG_POSITIVE_DC = 0x8

#: Flag del byte 10.
FLAG_PEAK = 0x1
FLAG_MANUAL_RANGE = 0x2
FLAG_RELATIVE = 0x4
FLAG_HOLD = 0x8

#: Flag del byte 7.
FLAG_STORED = 0x8


class DecodeError(ValueError):
    """Frame sintatticamente valido ma non decodificabile."""


@dataclass(frozen=True, slots=True)
class Reading:
    """Una singola misura decodificata."""

    value: float
    unit: str
    decimals: int
    raw: int
    function: int
    mode: int
    range: int
    flags: tuple[str, ...]
    overload: bool

    def to_dict(self) -> dict:
        return {
            "value": self.value,
            "unit": self.unit,
            "decimals": self.decimals,
            "raw": self.raw,
            "function": self.function,
            "mode": self.mode,
            "range": self.range,
            "flags": list(self.flags),
            "overload": self.overload,
        }


def compute_lrc(nibbles: Sequence[int]) -> int:
    """LRC: complemento a due, su 8 bit, della somma dei byte 0..11."""
    total = 0
    for index in range(0, 12, 2):
        total += (nibbles[index] << 4) | nibbles[index + 1]
    return (-total) & 0xFF


def decode_frame(nibbles: Sequence[int]) -> Reading:
    """Decodifica 14 nibble in una :class:`Reading`.

    Solleva :class:`DecodeError` se il checksum non torna o se la combinazione
    funzione/modo/range non e' nella tabella.
    """
    if len(nibbles) != FRAME_LEN:
        raise DecodeError(f"frame di {len(nibbles)} nibble, attesi {FRAME_LEN}")
    if any(not 0 <= nibble <= 0xF for nibble in nibbles):
        raise DecodeError("nibble fuori intervallo 0..15")

    expected = compute_lrc(nibbles)
    received = (nibbles[12] << 4) | nibbles[13]
    if expected != received:
        raise DecodeError(f"LRC errato: atteso {expected:02x}, ricevuto {received:02x}")

    key = (nibbles[9], nibbles[8], nibbles[7] & 0x7)
    if key not in SETTINGS:
        function, mode, range_ = key
        raise DecodeError(
            f"combinazione sconosciuta: funzione {function} modo {mode} range {range_}"
        )
    decimals, unit = SETTINGS[key]

    raw = (
        ((nibbles[2] << 4 | nibbles[3]) << 4 | nibbles[4]) << 4 | nibbles[5]
    )
    value = raw / 10**decimals
    if nibbles[6] & FLAG_NEGATIVE:
        value = -value

    flags: list[str] = []
    if nibbles[10] & FLAG_PEAK:
        flags.append("PEAK")
    if nibbles[10] & FLAG_MANUAL_RANGE:
        flags.append("MANUALE")
    if nibbles[10] & FLAG_RELATIVE:
        flags.append("REL")
    if nibbles[10] & FLAG_HOLD:
        flags.append("HOLD")
    if nibbles[7] & FLAG_STORED:
        flags.append("MEMORIA")
    if nibbles[6] & FLAG_POSITIVE_DC:
        flags.append("+DC")

    return Reading(
        value=value,
        unit=unit,
        decimals=decimals,
        raw=raw,
        function=nibbles[9],
        mode=nibbles[8],
        range=nibbles[7] & 0x7,
        flags=tuple(flags),
        overload=raw >= OVERLOAD_RAW,
    )


class FrameParser:
    """Riassembla il flusso di byte in frame da 14 nibble.

    Ogni byte dichiara la propria posizione nel nibble alto, quindi il parser
    si riallinea da solo: un byte fuori sequenza fa scartare il frame in corso
    senza perdere la sincronizzazione.
    """

    __slots__ = ("_nibbles", "_index", "bytes_received", "resyncs")

    def __init__(self) -> None:
        self._nibbles = [0] * FRAME_LEN
        self._index = 0
        self.bytes_received = 0
        self.resyncs = 0

    def feed(self, data: bytes) -> Iterator[list[int]]:
        """Consuma un blocco di byte e produce i frame completi."""
        for byte in data:
            self.bytes_received += 1
            position = (byte >> 4) - 1

            if not 0 <= position < FRAME_LEN:
                self.resyncs += 1
                self._index = 0
                continue

            if position != self._index:
                self.resyncs += 1
                self._index = 0
                if position != 0:
                    continue

            self._nibbles[position] = byte & 0x0F
            self._index = position + 1

            if self._index == FRAME_LEN:
                frame = self._nibbles
                self._nibbles = [0] * FRAME_LEN
                self._index = 0
                yield frame
