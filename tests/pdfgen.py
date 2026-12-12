"""Small PDF files with known content, for the tests.

Text is set in Helvetica (a standard PDF font, so nothing is embedded) at given places; an image
is a 4 x 4 px block of one color. Places are in points from the top left corner of the page, as
pdftotext reports them.
"""
from pathlib import Path


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def pdf_bytes(pages: list, size=(595, 842), producer: str = "pdfgen") -> bytes:
    """pages: one dict per page, {"text": [(x, top, size, string)], "images": [(x, top, w, h, (r, g, b))]}."""
    W, H = size
    objs = [b"", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"]
    kids = []
    for pg in pages:
        xobjects, content = [], []
        for k, (x, top, w, h, rgb) in enumerate(pg.get("images", [])):
            data = bytes(rgb) * 16
            objs.append(b"<< /Type /XObject /Subtype /Image /Width 4 /Height 4 /ColorSpace /DeviceRGB "
                        b"/BitsPerComponent 8 /Length %d >>\nstream\n" % len(data) + data + b"\nendstream")
            xobjects.append(f"/Im{k} {len(objs)} 0 R")
            content.append(f"q {w} 0 0 {h} {x} {H - top - h} cm /Im{k} Do Q")
        for x, top, sz, s in pg.get("text", []):
            content.append(f"BT /F1 {sz} Tf {x} {H - top - sz * 0.8:.2f} Td ({_esc(s)}) Tj ET")
        stream = "\n".join(content).encode("latin-1")
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {W} {H}] /Resources << /Font << /F1 3 0 R >> "
                    f"/XObject << {' '.join(xobjects)} >> >> /Contents {len(objs)} 0 R >>".encode())
        kids.append(len(objs))
    objs[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>".encode()
    objs.append(f"<< /Producer ({_esc(producer)}) >>".encode())
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % off for off in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R /Info %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, len(objs), xref)
    return out


def write_pdf(path: Path, pages: list, **kw) -> Path:
    path.write_bytes(pdf_bytes(pages, **kw))
    return path


def column(x: float, top: float, lines: list, size: float = 10, lead: float = 14) -> list:
    """Text items for lines set one under the other."""
    return [(x, top + k * lead, size, s) for k, s in enumerate(lines)]


def words(n0: int, n: int, per_line: int = 6) -> list:
    """Lines of distinct words t000, t001, ... so that every word is found in one place only."""
    ws = [f"t{k:03d}" for k in range(n0, n0 + n)]
    return [" ".join(ws[k:k + per_line]) for k in range(0, n, per_line)]
