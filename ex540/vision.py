"""Riconoscimento del display a 7 segmenti ripreso dalla telecamera.

Il modulo non conosce ne' la webcam ne' l'HTTP: riceve un frame in scala di
grigi e restituisce il testo letto. Questo lo rende testabile senza hardware
(vedi ``tests/test_vision.py``, che disegna cifre sintetiche) e riutilizzabile
con qualunque sorgente video.

Pipeline, tutta in Python puro:

1. ritaglio della regione di interesse (ROI) scelta dall'utente nella GUI;
2. binarizzazione con soglia di Otsu, con polarita' automatica (display
   positivo: segmenti scuri; display negativo/retroilluminato: segmenti chiari);
3. proiezione verticale delle colonne -> separazione dei glifi;
4. il punto decimale, che spesso tocca la cifra, viene riconosciuto come
   "coda" in basso a destra del glifo e staccato;
5. ogni glifo e' classificato leggendo i sette segmenti A..G, campionando
   una sotto-regione per segmento e usando un segmento come "acceso" se la
   sua densita' di inchiostro e' alta rispetto agli altri segmenti del glifo;
6. le cifre ricomposte formano il testo (``13.879``) e quindi il numero.

Il display e' a 40.000 conteggi, quindi la cifra piu' significativa puo'
restare spenta: i glifi assenti non producono caratteri, non zeri.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

# --------------------------------------------------------------------- glifi

#: Bit dei sette segmenti, nell'ordine in cui compaiono sul display.
SEG_A = 1
SEG_B = 2
SEG_C = 4
SEG_D = 8
SEG_E = 16
SEG_F = 32
SEG_G = 64

SEGMENT_NAMES = "ABCDEFG"

#: Cifra -> segmenti accesi.
DIGIT_MASKS: dict[str, int] = {
    "0": SEG_A | SEG_B | SEG_C | SEG_D | SEG_E | SEG_F,
    "1": SEG_B | SEG_C,
    "2": SEG_A | SEG_B | SEG_G | SEG_E | SEG_D,
    "3": SEG_A | SEG_B | SEG_G | SEG_C | SEG_D,
    "4": SEG_F | SEG_G | SEG_B | SEG_C,
    "5": SEG_A | SEG_F | SEG_G | SEG_C | SEG_D,
    "6": SEG_A | SEG_F | SEG_G | SEG_E | SEG_C | SEG_D,
    "7": SEG_A | SEG_B | SEG_C,
    "8": SEG_A | SEG_B | SEG_C | SEG_D | SEG_E | SEG_F | SEG_G,
    "9": SEG_A | SEG_B | SEG_C | SEG_D | SEG_F | SEG_G,
}

MASK_TO_CHAR: dict[int, str] = {mask: char for char, mask in DIGIT_MASKS.items()}

#: Sotto-regione (x0, y0, x1, y1) di ogni segmento, in frazioni del glifo.
#: Le fasce sono volutamente strette: il segmento deve riempirle, non sfiorarle.
SEGMENT_REGIONS: dict[int, tuple[float, float, float, float]] = {
    SEG_A: (0.18, 0.00, 0.82, 0.20),
    SEG_B: (0.66, 0.08, 1.00, 0.44),
    SEG_C: (0.66, 0.56, 1.00, 0.92),
    SEG_D: (0.18, 0.80, 0.82, 1.00),
    SEG_E: (0.00, 0.56, 0.34, 0.92),
    SEG_F: (0.00, 0.08, 0.34, 0.44),
    SEG_G: (0.18, 0.40, 0.82, 0.60),
}

#: Oltre questa quota di inchiostro il rettangolo e' pieno, non una cifra.
MAX_COVERAGE = 0.75

VALID_TEXT = re.compile(r"^-?\d+(?:\.\d+)?$")

#: Polarita' della binarizzazione.
INVERT_AUTO = "auto"
INVERT_DARK = "dark"
INVERT_LIGHT = "light"
INVERT_MODES = (INVERT_AUTO, INVERT_DARK, INVERT_LIGHT)


# ---------------------------------------------------------------------- dati


@dataclass(frozen=True, slots=True)
class Frame:
    """Un fotogramma in scala di grigi, un byte per pixel, riga per riga."""

    width: int
    height: int
    gray: bytes

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError("dimensioni del frame non valide")
        if len(self.gray) != self.width * self.height:
            raise ValueError(
                f"frame da {len(self.gray)} byte per {self.width}x{self.height} pixel"
            )


@dataclass(frozen=True, slots=True)
class Glyph:
    """Un glifo riconosciuto, con il rettangolo che lo contiene."""

    char: str
    confidence: float
    #: Rettangolo in pixel del frame completo.
    x0: int
    y0: int
    x1: int
    y1: int
    segments: tuple[str, ...] = ()
    dot: bool = False

    def to_dict(self) -> dict:
        return {
            "char": self.char,
            "confidence": round(self.confidence, 3),
            "x": self.x0,
            "y": self.y0,
            "w": self.x1 - self.x0 + 1,
            "h": self.y1 - self.y0 + 1,
            "segments": "".join(self.segments),
            "dot": self.dot,
        }


@dataclass(frozen=True, slots=True)
class Recognition:
    """Esito di una lettura: testo, valore numerico e affidabilita'."""

    text: str
    value: float | None
    decimals: int
    confidence: float
    accepted: bool
    reason: str | None = None
    invert: bool = False
    threshold: int = 0
    glyphs: tuple[Glyph, ...] = ()

    def to_dict(self) -> dict:
        return {
            "text": self.text,
            "value": self.value,
            "decimals": self.decimals,
            "confidence": round(self.confidence, 3),
            "accepted": self.accepted,
            "reason": self.reason,
            "invert": self.invert,
            "threshold": self.threshold,
            "glyphs": [glyph.to_dict() for glyph in self.glyphs],
        }


# ---------------------------------------------------------------- binarizzazione


def otsu_threshold(histogram: Sequence[int]) -> int:
    """Soglia di Otsu su un istogramma a 256 classi."""
    total = sum(histogram)
    if total == 0:
        return 127
    weighted_sum = sum(index * count for index, count in enumerate(histogram))
    weight_back = 0
    sum_back = 0.0
    best_variance = -1.0
    best = 127
    for index in range(256):
        weight_back += histogram[index]
        if weight_back == 0:
            continue
        weight_fore = total - weight_back
        if weight_fore == 0:
            break
        sum_back += index * histogram[index]
        mean_back = sum_back / weight_back
        mean_fore = (weighted_sum - sum_back) / weight_fore
        variance = weight_back * weight_fore * (mean_back - mean_fore) ** 2
        if variance > best_variance:
            best_variance = variance
            best = index
    return best


def _binarize(
    frame: Frame,
    box: tuple[int, int, int, int],
    fixed_threshold: int,
    invert: str,
) -> tuple[list[int], int, bool, int, int]:
    """Ritaglia il frame e restituisce (maschera, soglia, invertito, w, h)."""
    fx0, fy0, fx1, fy1 = box
    width = fx1 - fx0
    height = fy1 - fy0

    histogram = [0] * 256
    for y in range(fy0, fy1):
        base = y * frame.width
        for x in range(fx0, fx1):
            histogram[frame.gray[base + x]] += 1

    threshold = fixed_threshold if 0 < fixed_threshold < 255 else otsu_threshold(histogram)

    dark = sum(histogram[: threshold + 1])
    light = sum(histogram[threshold + 1 :])
    if invert == INVERT_DARK:
        inverted = False
    elif invert == INVERT_LIGHT:
        inverted = True
    else:
        # L'inchiostro e' la classe minoritaria: su un display normale sono i
        # segmenti scuri, su uno retroilluminato i segmenti chiari.
        inverted = light < dark

    mask = [0] * (width * height)
    for y in range(height):
        source = (fy0 + y) * frame.width + fx0
        base = y * width
        for x in range(width):
            value = frame.gray[source + x]
            if inverted:
                mask[base + x] = 1 if value > threshold else 0
            else:
                mask[base + x] = 1 if value <= threshold else 0

    return mask, threshold, inverted, width, height


# ------------------------------------------------------------------ geometria


def _column_runs(
    mask: Sequence[int], width: int, height: int
) -> list[tuple[int, int]]:
    """Raggruppa le colonne che contengono inchiostro in run contigue."""
    min_ink = max(2, int(round(0.03 * height)))
    ink_columns = [False] * width
    for x in range(width):
        count = 0
        for y in range(height):
            count += mask[y * width + x]
            if count >= min_ink:
                ink_columns[x] = True
                break

    runs: list[tuple[int, int]] = []
    start: int | None = None
    for x in range(width):
        if ink_columns[x] and start is None:
            start = x
        elif not ink_columns[x] and start is not None:
            runs.append((start, x - 1))
            start = None
    if start is not None:
        runs.append((start, width - 1))

    if len(runs) < 2:
        return runs

    # Non si richiudono i buchi larghi: la distanza fra due cifre e' sempre
    # maggiore di un pixel, quindi un buco di una sola colonna e' rumore
    # dentro la stessa cifra. Il punto decimale resta un run a se' e viene
    # attribuito alla cifra precedente in :func:`recognize`.
    merged = [runs[0]]
    for x0, x1 in runs[1:]:
        prev0, prev1 = merged[-1]
        if x0 - prev1 - 1 <= 1:
            merged[-1] = (prev0, x1)
        else:
            merged.append((x0, x1))
    return merged


def _ink_box(
    mask: Sequence[int], width: int, x0: int, x1: int
) -> tuple[int, int, int, int] | None:
    """Rettangolo dell'inchiostro contenuto fra due colonne (estremi inclusi)."""
    top: int | None = None
    bottom: int | None = None
    left: int | None = None
    right: int | None = None
    for y in range(len(mask) // width):
        base = y * width
        for x in range(x0, x1 + 1):
            if not mask[base + x]:
                continue
            if top is None:
                top = y
            bottom = y
            if left is None or x < left:
                left = x
            if right is None or x > right:
                right = x
    if top is None or bottom is None or left is None or right is None:
        return None
    return left, top, right, bottom


def _column_span(
    mask: Sequence[int], width: int, x: int, y0: int, y1: int
) -> tuple[int, int] | None:
    """Prima e ultima riga con inchiostro in una colonna."""
    first: int | None = None
    last: int | None = None
    for y in range(y0, y1 + 1):
        if mask[y * width + x]:
            if first is None:
                first = y
            last = y
    if first is None or last is None:
        return None
    return first, last


def _split_decimal_point(
    mask: Sequence[int], width: int, box: tuple[int, int, int, int]
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int] | None]:
    """Stacca il punto decimale, se e' attaccato al lato destro del glifo.

    Il punto e' una macchia bassa: le colonne che lo contengono hanno
    inchiostro solo nella parte bassa del rettangolo. Si tolgono dal bordo
    destro finche' la condizione vale.
    """
    x0, y0, x1, y1 = box
    bounding_height = y1 - y0 + 1
    cut = x1
    limit = y0 + int(round(0.55 * bounding_height))
    while cut > x0:
        span = _column_span(mask, width, cut, y0, y1)
        if span is None or span[0] < limit:
            break
        cut -= 1

    dot_width = x1 - cut
    if dot_width < 1 or dot_width > 0.45 * (x1 - x0 + 1):
        return box, None

    main = _ink_box(mask, width, x0, cut - 1)
    dot = _ink_box(mask, width, cut, x1)
    if main is None or dot is None:
        return box, None

    dot_height = dot[3] - dot[1] + 1
    if dot_height > 0.35 * bounding_height:
        return box, None
    return main, dot


def _inside(
    mask: Sequence[int], width: int, box: tuple[int, int, int, int], segment: int
) -> float:
    """Frazione di pixel di inchiostro nella sotto-regione di un segmento."""
    x0, y0, x1, y1 = box
    glyph_width = x1 - x0 + 1
    glyph_height = y1 - y0 + 1
    rx0, ry0, rx1, ry1 = SEGMENT_REGIONS[segment]
    px0 = x0 + int(round(rx0 * glyph_width))
    py0 = y0 + int(round(ry0 * glyph_height))
    px1 = min(x1, x0 + int(round(rx1 * glyph_width)) - 1)
    py1 = min(y1, y0 + int(round(ry1 * glyph_height)) - 1)
    if px1 < px0:
        px1 = px0
    if py1 < py0:
        py1 = py0

    total = (px1 - px0 + 1) * (py1 - py0 + 1)
    if total <= 0:
        return 0.0
    count = 0
    for y in range(py0, py1 + 1):
        base = y * width
        for x in range(px0, px1 + 1):
            count += mask[base + x]
    return count / total


def _classify(
    mask: Sequence[int],
    width: int,
    box: tuple[int, int, int, int],
    reference_height: float,
    reference_width: float,
    reference_center: float,
) -> tuple[str, float, tuple[str, ...]]:
    """Legge i sette segmenti di un glifo e ne ricava il carattere."""
    x0, y0, x1, y1 = box
    glyph_width = x1 - x0 + 1
    glyph_height = y1 - y0 + 1
    center = (y0 + y1) / 2

    # Barra orizzontale isolata a meta' altezza: segno meno. Il rettangolo
    # del meno e' largo quasi come una cifra ma alto solo lo spessore del
    # tratto, quindi non basta guardare l'altezza: serve anche la larghezza.
    if (
        glyph_height < 0.35 * reference_height
        and glyph_width >= 0.5 * reference_width
        and abs(center - reference_center) < 0.4 * reference_height
    ):
        return "-", 0.9, ()

    # Barra verticale stretta: la cifra 1 accende solo i due segmenti destri,
    # quindi il suo rettangolo e' molto piu' stretto delle altre cifre.
    narrow = glyph_width < 0.32 * glyph_height or (
        reference_width > 0
        and glyph_width < 0.55 * reference_width
        and glyph_height >= 0.6 * reference_height
    )
    if narrow and glyph_height >= 0.6 * reference_height:
        # Una cifra 1 e' due segmenti verticali separati da un'interruzione a
        # meta' altezza. Una barra continua (uno spigolo, il bordo del display)
        # non ce l'ha e non e' una cifra, anche se sembra un 1.
        rows: list[int] = []
        for y in range(y0, y1 + 1):
            base = y * width
            rows.append(sum(mask[base + x] for x in range(x0, x1 + 1)))
        peak = max(rows) if rows else 0
        if peak:
            middle = rows[int(0.40 * glyph_height) : int(0.60 * glyph_height) + 1]
            if middle and min(middle) > 0.5 * peak:
                return "?", 0.0, ()
        fill = _inside(mask, width, box, SEG_B) + _inside(mask, width, box, SEG_C)
        return "1", min(1.0, 0.55 + 0.5 * fill), ("B", "C")

    # Un glifo alto meno della meta' degli altri o con proporzioni da mattone
    # non e' una cifra: e' bordo del display, un riflesso o rumore.
    if glyph_height < 0.4 * reference_height:
        return "?", 0.0, ()
    aspect = glyph_width / glyph_height
    if not 0.2 <= aspect <= 1.25:
        return "?", 0.0, ()

    fractions = {segment: _inside(mask, width, box, segment) for segment in (
        SEG_A, SEG_B, SEG_C, SEG_D, SEG_E, SEG_F, SEG_G
    )}
    strongest = max(fractions.values())
    if strongest < 0.25:
        return "?", 0.0, ()

    lit = 0
    confidence = 0.0
    for segment, fraction in fractions.items():
        # Densita' relativa: compensa spessore del tratto e dimensione del
        # glifo. Un segmento spento resta intorno a 0, uno acceso vicino a 1.
        ratio = min(1.0, fraction / strongest)
        on = ratio >= 0.5
        if on:
            lit |= segment
            confidence += ratio
        else:
            confidence += 1.0 - ratio
    confidence = confidence / len(fractions)

    char = MASK_TO_CHAR.get(lit, "?")
    if char == "?":
        return "?", 0.0, tuple(_segment_names(lit))

    # Controllo strutturale: una cifra occupa circa meta' del proprio
    # rettangolo. Una macchia piena (riflesso, bordo del display) lo riempie
    # quasi tutto e non e' una cifra, anche se letta come "8".
    ink = 0
    for y in range(y0, y1 + 1):
        base = y * width
        for x in range(x0, x1 + 1):
            ink += mask[base + x]
    coverage = ink / (glyph_width * glyph_height)
    if coverage > MAX_COVERAGE:
        return "?", 0.0, ()

    return char, confidence, tuple(_segment_names(lit))


def _segment_names(mask_bits: int) -> list[str]:
    return [
        name
        for index, name in enumerate(SEGMENT_NAMES)
        if mask_bits & (1 << index)
    ]


# ------------------------------------------------------------------- lettura


def recognize(
    frame: Frame,
    roi: tuple[float, float, float, float] = (0.25, 0.30, 0.50, 0.25),
    *,
    threshold: int = 0,
    invert: str = INVERT_AUTO,
    min_confidence: float = 0.55,
) -> Recognition:
    """Legge il valore mostrato dal multimetro dentro la regione ``roi``.

    ``roi`` e' normalizzata (x, y, larghezza, altezza) su ``frame``. La funzione
    non solleva eccezioni: ogni problema diventa un :class:`Recognition` con
    ``accepted = False`` e una motivazione leggibile.
    """
    if invert not in INVERT_MODES:
        invert = INVERT_AUTO

    x, y, w, h = (max(0.0, min(1.0, float(part))) for part in roi)
    if w <= 0.0 or h <= 0.0:
        return Recognition("", None, 0, 0.0, False, "regione di interesse vuota")

    x0 = min(frame.width - 1, int(round(x * frame.width)))
    y0 = min(frame.height - 1, int(round(y * frame.height)))
    x1 = min(frame.width, max(x0 + 2, x0 + int(round(w * frame.width))))
    y1 = min(frame.height, max(y0 + 2, y0 + int(round(h * frame.height))))
    if x1 - x0 < 8 or y1 - y0 < 8:
        return Recognition("", None, 0, 0.0, False, "regione di interesse troppo piccola")

    mask, used_threshold, inverted, width, height = _binarize(
        frame, (x0, y0, x1, y1), threshold, invert
    )

    runs = _column_runs(mask, width, height)
    if not runs:
        return Recognition(
            "", None, 0, 0.0, False, "nessun segmento visibile nella regione",
            inverted, used_threshold,
        )

    boxes: list[tuple[tuple[int, int, int, int], bool]] = []
    for run_x0, run_x1 in runs:
        box = _ink_box(mask, width, run_x0, run_x1)
        if box is None:
            continue
        main, dot = _split_decimal_point(mask, width, box)
        # Se il punto non era attaccato alla cifra resta un rettangolo a se',
        # che verra' riconosciuto come punto nelle iterazioni successive.
        boxes.append((main, dot is not None))
        if dot is not None:
            boxes.append((dot, False))

    if not boxes:
        return Recognition(
            "", None, 0, 0.0, False, "nessun segmento visibile nella regione",
            inverted, used_threshold,
        )

    # Riferimenti comuni a tutti i glifi: il glifo piu' alto da' l'altezza,
    # la mediana dei centri da' l'asse orizzontale (per il segno meno).
    reference_height = max(box[3] - box[1] + 1 for box, _ in boxes)
    centers = sorted((box[1] + box[3]) / 2 for box, _ in boxes)
    reference_center = centers[len(centers) // 2]
    widths = sorted(box[2] - box[0] + 1 for box, _ in boxes)
    reference_width = float(widths[len(widths) // 2])

    # Un punto isolato (staccato dalla cifra) e' un glifo a se': lo si
    # riconosce per le dimensioni e lo si attribuisce al glifo precedente.
    glyphs: list[Glyph] = []
    worst = 1.0
    for box, dot in boxes:
        box_height = box[3] - box[1] + 1
        box_width = box[2] - box[0] + 1
        is_isolated_dot = (
            box_height < 0.45 * reference_height
            and box_width < 0.6 * reference_height
            and box_width > 0
        )
        if is_isolated_dot and glyphs and glyphs[-1].char.isdigit():
            previous = glyphs[-1]
            glyphs[-1] = Glyph(
                char=previous.char,
                confidence=previous.confidence,
                x0=previous.x0,
                y0=previous.y0,
                x1=previous.x1,
                y1=previous.y1,
                segments=previous.segments,
                dot=True,
            )
            continue

        char, confidence, segments = _classify(
            mask, width, box, reference_height, reference_width, reference_center
        )
        glyph = Glyph(
            char=char,
            confidence=confidence,
            x0=box[0],
            y0=box[1],
            x1=box[2],
            y1=box[3],
            segments=segments,
            dot=dot,
        )
        glyphs.append(glyph)
        worst = min(worst, confidence)

    # Rimappatura in coordinate del frame completo (la GUI disegna i
    # rettangoli dei glifi sopra il video).
    glyphs = [
        Glyph(
            char=glyph.char,
            confidence=glyph.confidence,
            x0=x0 + glyph.x0,
            y0=y0 + glyph.y0,
            x1=x0 + glyph.x1,
            y1=y0 + glyph.y1,
            segments=glyph.segments,
            dot=glyph.dot,
        )
        for glyph in glyphs
    ]

    if len(glyphs) > 8:
        return Recognition(
            "", None, 0, 0.0, False, "troppi glifi nella regione",
            inverted, used_threshold, tuple(glyphs),
        )

    if not any(glyph.char.isdigit() for glyph in glyphs):
        return Recognition(
            "", None, 0, 0.0, False, "nessuna cifra riconosciuta",
            inverted, used_threshold, tuple(glyphs),
        )

    text_parts: list[str] = []
    for glyph in glyphs:
        text_parts.append(glyph.char)
        if glyph.dot:
            text_parts.append(".")
    text = "".join(text_parts)

    unknown = any(glyph.char == "?" for glyph in glyphs)
    if unknown:
        return Recognition(
            text, None, 0, 0.0, False, "cifra non riconosciuta",
            inverted, used_threshold, tuple(glyphs),
        )

    if not VALID_TEXT.match(text) or len(text) > 12:
        return Recognition(
            text, None, 0, worst, False, f"testo non numerico: {text}",
            inverted, used_threshold, tuple(glyphs),
        )

    decimals = len(text.split(".", 1)[1]) if "." in text else 0
    value = float(text)
    accepted = worst >= min_confidence
    reason = None if accepted else (
        f"affidabilita' {worst:.2f} sotto la soglia {min_confidence:.2f}"
    )
    return Recognition(
        text,
        value,
        decimals,
        worst,
        accepted,
        reason,
        inverted,
        used_threshold,
        tuple(glyphs),
    )
