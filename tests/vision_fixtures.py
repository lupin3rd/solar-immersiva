"""Disegno di display a 7 segmenti sintetici, per i test del riconoscimento.

Nessun hardware: le cifre sono disegnate con la stessa geometria di un display
reale (sette segmenti, punto decimale in basso a destra) e poi sporcate con
rumore e sfocatura, cosi' i test verificano la pipeline completa.
"""

from __future__ import annotations

from dataclasses import dataclass

from ex540.vision import DIGIT_MASKS, SEG_A, SEG_B, SEG_C, SEG_D, SEG_E, SEG_F, SEG_G

#: Geometria del display sintetico, in pixel.
DIGIT_WIDTH = 34
DIGIT_HEIGHT = 62
STROKE = 7
DIGIT_GAP = 12
DOT_SPACE = 10
PADDING = 10


@dataclass
class Canvas:
    width: int
    height: int
    gray: bytearray

    def to_frame(self):
        from ex540.vision import Frame

        return Frame(self.width, self.height, bytes(self.gray))

    def rect(self, x0: int, y0: int, x1: int, y1: int, value: int) -> None:
        for y in range(max(0, y0), min(self.height, y1)):
            base = y * self.width
            for x in range(max(0, x0), min(self.width, x1)):
                self.gray[base + x] = value


def _draw_digit(canvas: Canvas, x: int, y: int, char: str, ink: int) -> None:
    mask = DIGIT_MASKS[char]
    w, h, t = DIGIT_WIDTH, DIGIT_HEIGHT, STROKE
    middle = (h - t) // 2
    lower = middle + t
    horizontal = (t, w - t)

    if mask & SEG_A:
        canvas.rect(x + horizontal[0], y, x + horizontal[1], y + t, ink)
    if mask & SEG_G:
        canvas.rect(x + horizontal[0], y + middle, x + horizontal[1], y + middle + t, ink)
    if mask & SEG_D:
        canvas.rect(x + horizontal[0], y + h - t, x + horizontal[1], y + h, ink)
    if mask & SEG_F:
        canvas.rect(x, y + t, x + t, y + middle, ink)
    if mask & SEG_B:
        canvas.rect(x + w - t, y + t, x + w, y + middle, ink)
    if mask & SEG_E:
        canvas.rect(x, y + lower, x + t, y + h - t, ink)
    if mask & SEG_C:
        canvas.rect(x + w - t, y + lower, x + w, y + h - t, ink)


def render(
    text: str,
    *,
    background: int = 205,
    ink: int = 35,
    noise: int = 0,
    blur: int = 0,
    padding: int = PADDING,
    seed: int = 1234,
    dot_offset: int = 0,
) -> Canvas:
    """Disegna ``text`` (cifre, ``.`` e ``-``) su un canvas in scala di grigi.

    ``dot_offset`` sposta il punto decimale a destra (positivo) o a sinistra
    (negativo): serve a simulare i display in cui il punto tocca la cifra.
    """
    cells = [char for char in text if char != "."]
    width = padding * 2 + len(cells) * (DIGIT_WIDTH + DIGIT_GAP) - DIGIT_GAP + DOT_SPACE
    height = padding * 2 + DIGIT_HEIGHT
    canvas = Canvas(width, height, bytearray([background]) * (width * height))

    cursor = padding
    for char in cells:
        if char == "-":
            middle = (DIGIT_HEIGHT - STROKE) // 2
            canvas.rect(
                cursor + STROKE,
                padding + middle,
                cursor + DIGIT_WIDTH - STROKE,
                padding + middle + STROKE,
                ink,
            )
        else:
            _draw_digit(canvas, cursor, padding, char, ink)
        cursor += DIGIT_WIDTH + DIGIT_GAP

    # Punto decimale: in basso a destra della cella della cifra che lo precede.
    index = text.find(".")
    if index > 0:
        digit_cell = len([char for char in text[:index] if char != "."]) - 1
        dot_x = padding + digit_cell * (DIGIT_WIDTH + DIGIT_GAP) + DIGIT_WIDTH + 2 + dot_offset
        dot_y = padding + DIGIT_HEIGHT - STROKE
        canvas.rect(dot_x, dot_y, dot_x + STROKE, dot_y + STROKE, ink)

    if noise:
        import random

        rng = random.Random(seed)
        for position in range(len(canvas.gray)):
            value = canvas.gray[position] + rng.randint(-noise, noise)
            canvas.gray[position] = max(0, min(255, value))

    if blur:
        canvas.gray = bytearray(_box_blur(canvas.gray, canvas.width, canvas.height, blur))

    return canvas


def _box_blur(data: bytearray, width: int, height: int, radius: int) -> bytearray:
    """Sfocatura a riquadro separabile, per simulare il fuori fuoco."""
    output = bytearray(len(data))
    window = radius * 2 + 1

    temporary = [0] * len(data)
    for y in range(height):
        base = y * width
        accumulator = 0
        for x in range(-radius, radius + 1):
            accumulator += data[base + min(width - 1, max(0, x))]
        for x in range(width):
            temporary[base + x] = accumulator // window
            accumulator += data[base + min(width - 1, x + radius + 1)]
            accumulator -= data[base + max(0, x - radius)]

    for x in range(width):
        accumulator = 0
        for y in range(-radius, radius + 1):
            accumulator += temporary[min(height - 1, max(0, y)) * width + x]
        for y in range(height):
            output[y * width + x] = accumulator // window
            accumulator += temporary[min(height - 1, y + radius + 1) * width + x]
            accumulator -= temporary[max(0, y - radius) * width + x]

    return output
