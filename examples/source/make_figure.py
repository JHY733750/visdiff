"""Draw the bar chart of the example note, in its "before" and "after" versions.

Usage: python3 make_figure.py OUTDIR. Writes OUTDIR/figure_before.png and OUTDIR/figure_after.png.
The two images differ only in the height of the August bar (EDIT 8 of example.tex).
"""
import sys
from pathlib import Path

from PIL import Image, ImageDraw

MONTHS = ["May", "June", "July", "August", "September"]
BEFORE = [2, 5, 11, 9, 4]
AFTER = [2, 5, 11, 13, 4]


def chart(values: list) -> Image.Image:
    w, h, base, top = 1200, 600, 520, 40
    im = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(im)
    d.line([(80, top), (80, base), (w - 40, base)], fill="black", width=3)
    for k in range(0, 16, 5):                                  # grid lines every five days
        y = base - k * (base - top) / 15
        d.line([(80, y), (w - 40, y)], fill=(210, 210, 210), width=1)
    step = (w - 160) / len(values)
    for i, val in enumerate(values):
        x0 = 100 + i * step + step * 0.15
        x1 = x0 + step * 0.6
        d.rectangle([x0, base - val * (base - top) / 15, x1, base], fill=(70, 120, 170))
    return im


def main() -> None:
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    chart(BEFORE).save(out / "figure_before.png")
    chart(AFTER).save(out / "figure_after.png")


if __name__ == "__main__":
    main()
