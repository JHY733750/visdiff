#!/usr/bin/env python3
"""visdiff: compare two built PDFs and show what changed on the printed page.

usage: visdiff BEFORE AFTER --explain FILE [-o FILE.pdf] [--open] [--note PLACE TEXT] [--box LABEL BPAGE:x0,y0,x1,y1 APAGE:x0,y0,x1,y1]

Each side is a file path or REV:PATH, a file at a git revision. The words of both documents and
their boxes are put in reading order over all pages and aligned as one sequence, so text that only
moves to the next column or page is no change. Running heads are left out. Each difference gets a
kind: removed, added, replaced, moved, resized, or image (an embedded image whose content changed).
The list of places is printed first, one line per place, for the agent that runs the tool. The
output is one PDF for the person who checks the changes: a summary page, then each place with what
the tool found, the marked before and after crops, and the agent's claim of why, from --explain,
then the page overviews. Every place needs a line in --explain, or the word "unknown" when the
agent does not know the reason: a first run without it prints the numbered places and writes no
report; the second run with --explain FILE writes it. Exit status: 0 no change, 1 changes (report
written), 2 error, including a missing --explain or a place without a line in it.

The reasons for each rule are in README.md, in the section "How it works".
"""
from __future__ import annotations

import argparse
import bisect
import difflib
import functools
import hashlib
import html
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
import zipfile
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import io
import struct
import zlib

from PIL import Image, ImageChops, ImageDraw, ImageFont

VERSION = "0.4"

# Lengths are fractions of the median word height on the page, so that one rule fits a large-format
# page (words 33 pt high) and an A4 page of body text (11 pt).
LINE_TOL = 0.5        # boxes whose tops differ by less than this are on one row (a subscript too)
NUMBER_BUCKET = 0.5   # horizontal bucket of a number on a row with several numbers (a table row)
PLACE_GAP = 3.0       # changes nearer than this are one place
CONTEXT = 1.2         # a crop shows this much above and below its words
PAGE_BAND = 0.08      # fraction of the page height, top and bottom, where page numbers are looked for
RESIZE = 0.08         # a word whose height changed by more than this fraction is resized
SHORT_MOVE = 3        # a move of fewer words counts only when it lands within NEAR words of its old place
NEAR = 30
MAX_WINDOW = 4        # a moved block may be in this many runs on one side (a paragraph across a page)
IMAGE_PAGES = 3       # a gone image and a new image this many pages apart or less can be one image replaced
MAX_PX = 2000         # the long side of every image: an image viewer shows it whole at this size
WORD_PX = 30          # word height in pixels at which pages are rendered: about 11 pt on a report page
MIN_WORD_PX = 28      # below this (10 pt on a report page), before and after are put one above the other
GAP_PX = 24
FURNITURE_PAGES = 3   # a row in the top or bottom band whose words (without digits) are on this many pages is a running head
MIN_RELOCATE = 15     # characters (without spaces) and MIN_MOVED_WORDS words: a shorter run shared by a removed
GAP_FILL = 3          # words between two moved parts of one run that moved with them
BAG_MIN, BAG_SHARE = 10, 0.7   # a moved table read in another order: shared words, and their share of the smaller run
MIN_MOVED_WORDS = 5   # and an added run is an edit, not a move by the text flow ("Fig. 4", "[9]" are in many runs)

# the report: one PDF of page images, PAGE_DPI pixels per inch
PAGE_W, PAGE_H, PAGE_DPI = 2800, 1980, 200
MARGIN, FOOT, ROW_GAP = 70, 56, 36
CONTENT_W = PAGE_W - 2 * MARGIN                # the evidence takes the full width of the page
TABLE_REACH = 5.0     # a crop of a table row grows by whole rows up to this many word heights...
TABLE_GAP = 1.8       # ...across vertical gaps of at most this many word heights (headings, caption)
BODY_PT = 27
NUMBER = re.compile(r"^[-+−]?\d+([.,]\d+)*%?$")
LEADER = re.compile(r"^[.·․…⋅]+$")
PAGE_NUMBER = re.compile(r"^[-–—]?(\d+|[ivxlcdm]+)[-–—]?$", re.IGNORECASE)   # "11", "- 11 -", "vi"
# colour marks changes only; each mark also has its own shape, so that it reads without colour:
# removed is struck through, added is underlined, moved is outlined, a changed image area is a thick frame
COLOR = {"del": (215, 45, 45), "add": (25, 150, 60), "move": (40, 90, 220), "resize": (40, 90, 220),
         "image": (230, 125, 0), "box": (40, 90, 220)}
NEUTRAL = (70, 70, 80)    # place numbers, borders, before and after labels
UNKNOWN = "unknown"       # the --explain text for a place whose reason the agent does not know
FONTS = ["/System/Library/Fonts/AppleSDGothicNeo.ttc", "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
         "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
         "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc"]
# for a character that the first font cannot draw (Greek, math symbols), in the explanation text
FALLBACK_FONTS = ["/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
                  "/System/Library/Fonts/Supplemental/STIXTwoMath.otf",
                  "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]


class Fail(Exception):
    """An error that stops the tool with exit status 2."""


@dataclass
class Word:
    page: int
    box: tuple
    text: str
    row: int = -1
    bucket: int | None = None   # rough horizontal place of a number in a table row


@dataclass
class Unit:
    """One aligned token: a word, or two words joined at a hyphen at the end of a line."""
    token: str
    words: list


@dataclass
class Doc:
    name: str
    path: Path
    sha: str
    time: str
    npages: int
    sizes: list = field(default_factory=list)
    words: list = field(default_factory=list)
    rows: list = field(default_factory=list)       # (page, box) of each row
    units: list = field(default_factory=list)
    labels: dict = field(default_factory=dict)     # page index -> printed page number
    heights: dict = field(default_factory=dict)    # page index -> median word height
    images: list = field(default_factory=list)     # (page, box, hash, file)
    table_rows: set = field(default_factory=set)   # row indices of rows that are table rows
    cells: dict = field(default_factory=dict)      # row index -> (page, cell number): the lines of one table row
    conversion: str = ""                         # renderer and source format, when converted
    pdf_sha: str = ""                            # rendered PDF hash; sha identifies the source bytes

    def label(self, p: int) -> str:
        lab = self.labels.get(p)
        return f"p.{lab} ({p + 1})" if lab and lab != str(p + 1) else f"p.{p + 1}"

    def h(self, p: int) -> float:
        return self.heights.get(p) or (sorted(self.heights.values())[len(self.heights) // 2]
                                       if self.heights else 10.0)


@dataclass
class Change:
    kind: str
    a: list = field(default_factory=list)          # unit indices in BEFORE
    b: list = field(default_factory=list)          # unit indices in AFTER
    a_at: int | None = None                        # where the change sits on the side that has no
    b_at: int | None = None                        # words: a unit index, len(units) at the very end
    a_box: tuple | None = None                     # (page, box) for an image or --box
    b_box: tuple | None = None
    note: str = ""
    a_img: Path | None = None                      # the extracted image file of an image change
    b_img: Path | None = None


@dataclass
class Place:
    changes: list
    regions: dict = field(default_factory=dict)    # "a"/"b" -> list of (page, box)
    context: dict = field(default_factory=dict)    # "a"/"b" -> list of (page, "above"/"below", box): the
                                                   # caption and headings of a table too long for one crop
    number: int = 0


@dataclass
class Result:
    a: Doc
    b: Doc
    identical: bool = False
    changes: list = field(default_factory=list)
    places: list = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    versions: str = ""
    unexplained: list = field(default_factory=list)  # places without a line in --explain


# ---------------------------------------------------------------------------------------------
# programs

# A program not on PATH is looked for in these folders too: a process that an editor starts without the
# login shell's environment can have only /usr/bin:/bin:/usr/sbin:/sbin.
INSTALL_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")


def find(prog: str) -> str | None:
    return shutil.which(prog) or shutil.which(prog, path=os.pathsep.join(INSTALL_DIRS))


def need(prog: str) -> str:
    path = find(prog)
    if not path:
        raise Fail(f"the program {prog} is not on PATH or in {', '.join(INSTALL_DIRS)}")
    return path


def run(cmd: list, what: str) -> str:
    r = subprocess.run([need(cmd[0])] + cmd[1:], capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise Fail(f"{what}: {cmd[0]} failed: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout


def versions() -> str:
    r = subprocess.run([need("pdftotext"), "-v"], capture_output=True, text=True)
    m = re.search(r"version ([\d.]+)", r.stderr + r.stdout)
    import PIL
    return f"visdiff {VERSION} · poppler {m.group(1) if m else '?'} · Pillow {PIL.__version__}"


# ---------------------------------------------------------------------------------------------
# 1-2 resolve and check the inputs

OFFICE_FORMATS = {".docx", ".doc", ".odt", ".rtf", ".pptx", ".ppt", ".odp"}
POSTSCRIPT_FORMATS = {".eps", ".ps"}
INPUT_FORMATS = {".pdf"} | OFFICE_FORMATS | POSTSCRIPT_FORMATS
CONVERSION_TIMEOUT = 120


def _convert_run(cmd: list, name: str, timeout: float = CONVERSION_TIMEOUT) -> str:
    """Run a converter without a terminal, and stop its process group on timeout."""
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, errors="replace",
                                start_new_session=os.name == "posix")
    except OSError as e:
        raise Fail(f"{name}: cannot start the converter ({e})") from e
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            proc.kill()
        proc.communicate()
        raise Fail(f"{name}: conversion timed out after {timeout:g} seconds") from None
    if proc.returncode:
        detail = (err.strip() or out.strip() or f"exit status {proc.returncode}")[-1000:]
        raise Fail(f"{name}: conversion failed ({detail})")
    return (out + "\n" + err).strip()


def _office_program() -> str:
    for program in ("soffice", "libreoffice"):
        path = find(program)
        if path:
            return path
    mac = Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")
    if mac.is_file():
        return str(mac)
    raise Fail("LibreOffice is required for Word documents and slides. Install LibreOffice, then run again.")


def _source_format(name: str, path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix not in INPUT_FORMATS:
        if not suffix:
            with path.open("rb") as stream:
                if b"%PDF-" in stream.read(1024):
                    return ".pdf"
        raise Fail(f"{name}: unsupported input format '{suffix or '(none)'}'. "
                   "Use PDF, Word documents, slides, or PostScript.")
    if suffix == ".pdf":
        return suffix
    data = path.read_bytes()
    valid = bool(data)
    if suffix in {".docx", ".pptx", ".odt", ".odp"}:
        required = {".docx": "word/document.xml", ".pptx": "ppt/presentation.xml",
                    ".odt": "content.xml", ".odp": "content.xml"}[suffix]
        try:
            with zipfile.ZipFile(path) as archive:
                valid = required in archive.namelist() and archive.testzip() is None
        except (OSError, zipfile.BadZipFile, RuntimeError):
            valid = False
    elif suffix in {".doc", ".ppt"}:
        valid = data.startswith(bytes.fromhex("d0cf11e0a1b11ae1"))
    elif suffix == ".rtf":
        valid = data.lstrip().startswith(b"{\\rtf")
    elif suffix in POSTSCRIPT_FORMATS:
        valid = data.startswith(b"%!")
    if not valid:
        raise Fail(f"{name}: invalid or damaged {suffix} file")
    return suffix


def prepare(name: str, tmp: Path) -> Doc:
    """Freeze source bytes before conversion. Each input gets its own output and user profile."""
    folder = Path(tempfile.mkdtemp(prefix="input-", dir=tmp)).resolve()
    original, when = resolve(name, folder)
    suffix = _source_format(name, original)
    source = folder / f"source{suffix}"
    shutil.copy2(original, source)
    if suffix == ".pdf":
        return check(name, source, when)
    output = folder / "output"
    output.mkdir()
    rendered = output / "source.pdf"
    if suffix in OFFICE_FORMATS:
        program = _office_program()
        version = _convert_run([program, "--version"], name, 15).splitlines()
        if not version:
            raise Fail(f"{name}: LibreOffice returned no version information")
        profile = (folder / "profile").as_uri()
        _convert_run([program, f"-env:UserInstallation={profile}", "--headless", "--nologo",
                      "--nodefault", "--norestore", "--convert-to", "pdf", "--outdir", str(output),
                      str(source)], name, CONVERSION_TIMEOUT)
        conversion = f"{version[0]}; converted from {suffix}. Fonts and page layout can change."
    else:
        program = find("gs")
        if not program:
            raise Fail("Ghostscript is required for PostScript. Install Ghostscript, then run again.")
        version = _convert_run([program, "--version"], name, 15).splitlines()
        if not version:
            raise Fail(f"{name}: Ghostscript returned no version information")
        cmd = [program, "-dSAFER", "-dBATCH", "-dNOPAUSE", "-sDEVICE=pdfwrite", "-dAutoRotatePages=/None"]
        if suffix == ".eps":
            cmd.append("-dEPSCrop")
        _convert_run(cmd + [f"-sOutputFile={rendered}", str(source)], name, CONVERSION_TIMEOUT)
        conversion = f"Ghostscript {version[0]}; converted from {suffix}. Fonts and page layout can change."
    if not rendered.is_file() or not rendered.stat().st_size:
        raise Fail(f"{name}: conversion produced no PDF. The file can be damaged or password protected.")
    return check(name, rendered, when, source=source, conversion=conversion)


def resolve(side: str, tmp: Path) -> tuple:
    """A file path, or REV:PATH read with git into a temporary file. Returns (path, time or None)."""
    if Path(side).is_file():
        return Path(side), None
    if ":" in side:
        rev, rel = side.split(":", 1)
        r = subprocess.run([need("git"), "show", f"{rev}:./{rel}"], capture_output=True)
        if r.returncode:
            raise Fail(f"{side}: {r.stderr.decode(errors='replace').strip()}")
        p = tmp / f"rev{len(list(tmp.iterdir()))}_{Path(rel).name}"
        p.write_bytes(r.stdout)
        t = subprocess.run([need("git"), "log", "-1", "--format=%ci", rev], capture_output=True, text=True).stdout
        return p, t.strip()[:19]
    raise Fail(f"{side}: no such file")


def check(name: str, path: Path, t: str | None, source: Path | None = None, conversion: str = "") -> Doc:
    r = subprocess.run([need("pdfinfo"), str(path)], capture_output=True, text=True, errors="replace")
    m = re.search(r"^Pages:\s+(\d+)", r.stdout, re.M)
    if r.returncode or not m:
        raise Fail(f"{name}: not a complete PDF ({(r.stderr.strip().splitlines() or ['pdfinfo failed'])[-1]})")
    data = path.read_bytes()
    # pdfinfo repairs a file that a build is still writing; a complete PDF ends with %%EOF
    if b"%%EOF" not in data[-1024:]:
        raise Fail(f"{name}: not a complete PDF (no %%EOF at the end; is a build still writing it?)")
    source = source or path
    when = t or time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(source.stat().st_mtime))
    return Doc(name, path, hashlib.sha256(source.read_bytes()).hexdigest(), when, int(m.group(1)),
               conversion=conversion, pdf_sha=hashlib.sha256(data).hexdigest())


# ---------------------------------------------------------------------------------------------
# 3-5 extract the words, put them in reading order, clean the tokens

TAG = re.compile(r'<page width="([\d.]+)" height="([\d.]+)">|<line xMin="([\d.]+)" yMin="([\d.]+)" '
                 r'xMax="([\d.]+)" yMax="([\d.]+)">|<word xMin="([\d.]+)" yMin="([\d.]+)" '
                 r'xMax="([\d.]+)" yMax="([\d.]+)">([^<]*)</word>')


def extract(doc: Doc) -> list:
    """Pages, each a list of lines (box, [(box, text)]), from pdftotext -bbox-layout."""
    pages = []
    for m in TAG.finditer(run(["pdftotext", "-bbox-layout", str(doc.path), "-"], doc.name)):
        if m.group(1):
            doc.sizes.append((float(m.group(1)), float(m.group(2))))
            pages.append([])
        elif m.group(3):
            pages[-1].append((tuple(float(v) for v in m.group(3, 4, 5, 6)), []))
        else:
            text = unicodedata.normalize("NFC", html.unescape(m.group(11)))
            if text.strip():
                pages[-1][-1][1].append((tuple(float(v) for v in m.group(7, 8, 9, 10)), text))
    return [[ln for ln in page if ln[1]] for page in pages]


CELL_GAP = 1.5   # a gap this many word heights wide inside a row separates two table cells
TEXT_WORDS = 4   # a line of running text has at least this many words; a table cell has one or two
TEXT_LINES = 3   # and a column of text has at least this many such lines
BAND_GAP = 0.8   # an empty strip at least this many word heights high separates two bands of a page
COLUMN_SEP = 0.6 # an empty strip at least this many word heights wide can be the gap between two columns


def _column_gap(words: list, h: float):
    """The gap between two columns of running text in a region, or None. A gap is an x interval
    at least COLUMN_SEP word heights wide where no word of the region is (LaTeX sets 10 pt between
    columns, about one word height; a space between words lines up over many lines only by chance).
    It counts only when TEXT_LINES lines or more before it, and one line or more after it (the next
    column can be short, at the end of a text), have TEXT_WORDS words or more that are not numbers.
    The columns of a table have gaps too, but its cells are numbers and short words, so the rows of a
    table stay whole. The widest such gap is taken."""
    spans = sorted((b[0], b[2]) for b, _ in words)
    gaps, right = [], spans[0][1]
    for x0, x1 in spans[1:]:
        if x0 - right >= COLUMN_SEP * h:
            gaps.append((right, x0))
        right = max(right, x1)
    text = [(round(b[1]), (b[0] + b[2]) / 2) for b, t in words if not NUMBER.match(t)]

    def text_lines(x0, x1) -> int:
        """The number of lines that have TEXT_WORDS words or more between x0 and x1."""
        per: Counter = Counter(y for y, x in text if x0 < x < x1)
        return sum(1 for n in per.values() if n >= TEXT_WORDS)
    # a row of a table with sentences in its cells has two lines, the second one maybe short: each
    # cell is a column of its own. A short region needs fewer lines of running text, one less than it has.
    need = min(TEXT_LINES, max(1, len({y for y, _ in text}) - 1))
    best = None
    for g0, g1 in gaps:
        if (text_lines(float("-inf"), g0) >= need and text_lines(g1, float("inf")) >= 1
                and (best is None or g1 - g0 > best[1] - best[0])):
            best = (g0, g1)
    return best


def _bands(words: list, h: float) -> list:
    """The words of a region in bands from top to bottom, split at empty strips across the whole
    region at least BAND_GAP word heights high: a title, a table across both columns, a footnote."""
    out, bottom = [], None
    for w in sorted(words, key=lambda w: w[0][1]):
        if out and w[0][1] - bottom < BAND_GAP * h:
            out[-1].append(w)
            bottom = max(bottom, w[0][3])
        else:
            out.append([w])
            bottom = w[0][3]
    return out


def _cell_spans(boxes: list, h: float) -> list:
    """Return the horizontal spans of cells separated by wide spaces."""
    spans = []
    for b in sorted(boxes):
        if not spans or b[0] - spans[-1][1] >= CELL_GAP * h:
            spans.append((b[0], b[2]))
        else:
            spans[-1] = (spans[-1][0], max(spans[-1][1], b[2]))
    return spans


def _table_caption(words: list) -> bool:
    if not words:
        return False
    top = min(b[1] for b, _ in words)
    heights = sorted(b[3] - b[1] for b, _ in words)
    # Different fonts on one line can have different top coordinates.
    first_line = [w for w in words if w[0][1] - top < LINE_TOL * heights[len(heights) // 2]]
    text = " ".join(t for b, t in sorted(first_line, key=lambda w: w[0][0]))
    match = CAPTION.match(text)
    return bool(match and match.group(1).lower() in ("table", "tab.", "표"))


def _compact_cells(words: list, h: float, depth: int, cells: dict):
    """Keep compact table cells separate when wrapping changes the row order.

    Require a caption on its own row, repeated column starts, and clear column gaps.
    Ordinary table and prose cuts keep their existing order.
    """
    def boundaries_for(body, starts):
        boundaries = []
        for start in starts[1:]:
            left = [b for b, _ in body if b[0] < start - h / 2]
            right = [b for b, _ in body if b[0] >= start - h / 2]
            if not left or not right:
                return None
            end, begin = max(b[2] for b in left), min(b[0] for b in right)
            if end >= begin:
                return None
            boundaries.append((end + begin) / 2)
        return boundaries

    rows = []
    for word in sorted(words, key=lambda w: (w[0][1], w[0][0])):
        if rows and abs(word[0][1] - rows[-1][0][0][1]) < LINE_TOL * h:
            rows[-1].append(word)
        else:
            rows.append([word])
    candidates = []
    for caption_index, caption in enumerate(rows):
        if not _table_caption(caption):
            continue
        for direction in (1, -1):
            region = []
            edge = max(b[3] for b, _ in caption) if direction == 1 else min(b[1] for b, _ in caption)
            indices = range(caption_index + direction, len(rows) if direction == 1 else -1, direction)
            for index in indices:
                row = rows[index]
                top, bottom = min(b[1] for b, _ in row), max(b[3] for b, _ in row)
                gap = top - edge if direction == 1 else edge - bottom
                if gap >= BAND_GAP * h or _table_caption(row):
                    break
                edge = bottom if direction == 1 else top
                region.append(row)
            if direction == -1:
                region.reverse()
            candidates.append((caption, region))
    for caption, region in candidates:
        evidence = []
        for index, row in enumerate(region):
            spans = _cell_spans([b for b, _ in row], h)
            if len(spans) >= 2:
                evidence.append((index, [a for a, b in spans]))
        for first, starts in evidence:
            matching = [index for index, other in evidence if index >= first and len(other) == len(starts)
                        and all(abs(a - b) <= h for a, b in zip(starts, other))]
            if len(matching) < 2:
                continue
            caption_spans = _cell_spans([b for b, _ in caption], h)
            if len(caption_spans) != 1 or abs(caption_spans[0][0] - starts[0]) > h:
                continue
            last = max(matching)
            while last + 1 < len(region):
                extended = [w for row in region[first:last + 2] for w in row]
                if boundaries_for(extended, starts) is None:
                    break
                last += 1
            body = [w for row in region[first:last + 1] for w in row]
            if max(b[3] for b, _ in body) - min(b[1] for b, _ in body) > 8 * h:
                break
            boundaries = boundaries_for(body, starts)
            if boundaries is None:
                continue
            ids = {id(w) for w in body}
            if any(key in cells for key in ids):
                continue
            first_y = min(b[1] for b, _ in body)
            before = [w for w in words if id(w) not in ids and w[0][1] < first_y]
            after = [w for w in words if id(w) not in ids and w[0][1] >= first_y]
            cid = len(set(cells.values())) + 1
            cells.update((id(w), cid) for w in body)
            groups = _cuts(before, h, depth + 1, cells) if before else []
            groups += [[w for w in body if bisect.bisect(boundaries, (w[0][0] + w[0][2]) / 2) == column]
                       for column in range(len(boundaries) + 1)]
            if after:
                groups += _cuts(after, h, depth + 1, cells)
            return groups
    return None


def _cuts(words: list, h: float, depth: int = 0, cells: dict | None = None) -> list:
    """The words of a region in reading order, as groups: a recursive cut of the page. A region is
    split at the gap between two columns of running text, and the columns are read from left to
    right. A region without such a gap is split into bands, read from top to bottom. Bands next to
    each other that have the same column gap are one region again, so that an empty strip that
    happens to cross both columns does not change the order; so is a band that lies in one of the
    columns (the rest of the long column beside a short one). Each part is cut again."""
    cells = {} if cells is None else cells
    if len(words) < 2 or depth > 40:
        return [words]
    gap = _column_gap(words, h)
    if gap:
        mid = (gap[0] + gap[1]) / 2
        return (_cuts([w for w in words if (w[0][0] + w[0][2]) / 2 < mid], h, depth + 1, cells)
                + _cuts([w for w in words if (w[0][0] + w[0][2]) / 2 >= mid], h, depth + 1, cells))
    compact = _compact_cells(words, h, depth, cells)
    if compact is not None:
        return compact
    bands = _bands(words, h)
    if len(bands) == 1:
        return [words]
    def clear(ws, g):                              # no word of ws crosses the middle of the gap g
        mid = (g[0] + g[1]) / 2                    # (the lines of one band can end before the others)
        return all(not b[0] < mid < b[2] for b, _ in ws)
    groups: list = []                              # [words, column gap, bands]
    for band in bands:
        g = _column_gap(band, h)
        last = groups[-1][1] if groups else None
        # Keep captions separate from repeated cell bands. A single prose band can still continue in its column.
        if ((_table_caption(band) and last and len(groups[-1][2]) >= 2)
                or (groups and _table_caption(groups[-1][0]))):
            groups.append([band, g, [band]])
        elif g and last and g[0] < last[1] and last[0] < g[1]:
            groups[-1] = [groups[-1][0] + band, (max(g[0], last[0]), min(g[1], last[1])), groups[-1][2] + [band]]
        elif last and not g and clear(band, last):
            groups[-1][0] += band                  # a band in one of the columns, below a short one
            groups[-1][2].append(band)
        elif g and groups and not last and clear(groups[-1][0], g):
            groups[-1] = [groups[-1][0] + band, g, groups[-1][2] + [band]]
        else:
            groups.append([band, g, [band]])
    out = []
    for index, (ws, g, parts) in enumerate(groups):
        preceding = groups[index - 1][0] if index else []
        captioned = (_table_caption(preceding)
                     and min(b[1] for b, _ in ws) - max(b[3] for b, _ in preceding) <= 3 * TABLE_GAP * h)
        following = groups[index + 1][0] if index + 1 < len(groups) else []
        if (_table_caption(following)
                and min(b[1] for b, _ in following) - max(b[3] for b, _ in ws) <= 3 * TABLE_GAP * h):
            # A caption followed by another table belongs to that table.
            after = [w for group in groups[index + 2:] for w in group[0]]
            line_tops = sorted({round(b[1]) for b, _ in after})[:3]
            next_table = (after and min(b[1] for b, _ in after) - max(b[3] for b, _ in following) <= 3 * TABLE_GAP * h
                          and sum(len(_cell_spans([b for b, _ in after if round(b[1]) == top], h)) >= 2
                                  for top in line_tops) >= 2)
            captioned = captioned or not next_table
        paired = g and all(any(b[2] <= g[0] for b, _ in part)
                           and any(b[0] >= g[1] for b, _ in part) for part in parts)
        short = all(len({round(b[1]) for b, _ in part}) <= TEXT_LINES for part in parts)
        if g and len(parts) >= 2 and (short or (captioned and paired)):
            # A nearby table caption also identifies longer paired cells.
            for part in parts:
                cid = len(set(cells.values())) + 1
                cells.update((id(w), cid) for w in part)
        if g and len(groups) == 1:                 # all bands share one gap: split there
            mid = (g[0] + g[1]) / 2
            out += _cuts([w for w in ws if (w[0][0] + w[0][2]) / 2 < mid], h, depth + 1, cells)
            out += _cuts([w for w in ws if (w[0][0] + w[0][2]) / 2 >= mid], h, depth + 1, cells)
        else:
            out += _cuts(ws, h, depth + 1, cells) if len(groups) > 1 else [ws]
    return out


def _order(lines: list, h: float) -> list:
    """Groups of lines in reading order, each with its cell: (lines, cell number or None). pdftotext
    joins the lines of two columns into one line when their baselines agree, and it gives each cell
    of a wide table as a line of its own, so the page is cut at the level of words, and the words of
    each group are made into lines again. A cell number is shared by the cells of one table row."""
    out, cells = [], {}
    for group in _cuts([w for _, ws in lines for w in ws], h, cells=cells):
        rows: list = []
        for w in sorted(group, key=lambda w: (w[0][1], w[0][0])):
            b = w[0]
            if rows and abs(b[1] - rows[-1][0][1]) < LINE_TOL * h:
                r = rows[-1]
                r[0] = (min(r[0][0], b[0]), min(r[0][1], b[1]), max(r[0][2], b[2]), max(r[0][3], b[3]))
                r[1].append(w)
            else:
                rows.append([b, [w]])
        out.append(([(tuple(box), sorted(ws, key=lambda w: w[0][0])) for box, ws in rows], cells.get(id(group[0]))))
    return out


def _key(words: list) -> str:
    return re.sub(r"[\d\s]", "", "".join(t for _, t in words))


def read(doc: Doc, counts: Counter) -> None:
    """Fill doc.words, doc.rows, doc.units, doc.labels and doc.heights."""
    pages = extract(doc)

    def band(p, box):
        H = doc.sizes[p][1]
        return box[3] < H * PAGE_BAND or box[1] > H * (1 - PAGE_BAND)
    # A running head (the journal name, the authors, the short title) is a line in the top or bottom
    # band whose words, without digits, are a phrase that such lines have on FURNITURE_PAGES pages
    # or more. When the text flow changes, its words land in other places of the reading order, and
    # each landing is a change with no meaning. It is left out, like a page number. A line made of
    # several of these phrases (the author line and the journal name on one line) is one too.
    pages_of: dict = {}
    for p, lines in enumerate(pages):
        for box, words in lines:
            if band(p, box) and _key(words):
                pages_of.setdefault(_key(words), set()).add(p)
    phrases = sorted((k for k, ps in pages_of.items() if len(ps) >= FURNITURE_PAGES), key=len, reverse=True)

    def running_head(words):
        k = _key(words)
        for ph in phrases:
            k = k.replace(ph, "")
        return bool(_key(words)) and not k

    for p, lines in enumerate(pages):
        # the dots of a leader in a table of contents: their count changes with the length of the
        # entry, and pdftotext makes each dot its own line, in columns that look like page columns.
        # They are left out, and counted, before the reading order is found.
        kept = []
        for box, words in lines:
            if band(p, box) and running_head(words):
                counts["running heads"] += 1
                nums = [t for _, t in words if PAGE_NUMBER.match(t)]
                if len(nums) == 1:
                    doc.labels.setdefault(p, nums[0].strip("-–—"))
                continue
            dots = [w for w in words if LEADER.match(w[1])]
            if len(dots) == len(words) or len(dots) >= 3:
                counts["leader dots"] += len(dots)
                words = [w for w in words if not LEADER.match(w[1])]
            if words:
                kept.append((box, words))
        lines = kept
        hs = sorted(b[3] - b[1] for ln in lines for b, _ in ln[1])
        if not hs:
            continue
        h = doc.heights[p] = hs[len(hs) // 2]
        rows = []
        row_cell = []
        for leaf, cell in _order(lines, h):
            leaf_rows = []
            for box, words in sorted(leaf, key=lambda ln: (ln[0][1], ln[0][0])):
                r = leaf_rows[-1] if leaf_rows else None
                if r and (abs(box[1] - r[0][1]) < LINE_TOL * h or r[0][1] <= (box[1] + box[3]) / 2 <= r[0][3]):
                    r[0] = (min(r[0][0], box[0]), min(r[0][1], box[1]), max(r[0][2], box[2]), max(r[0][3], box[3]))
                    r[1].extend(words)
                else:
                    leaf_rows.append([box, list(words)])
            rows += leaf_rows
            row_cell += [cell] * len(leaf_rows)
        W, H = doc.sizes[p]
        nums = [sum(1 for _, t in words if NUMBER.match(t)) for _, words in rows]

        def cells(words):                          # the gaps of CELL_GAP or more inside a row
            xs = sorted(b for b, _ in words)
            return sum(1 for a, b in zip(xs, xs[1:]) if b[0] - a[2] >= CELL_GAP * h)
        gaps = [cells(words) for _, words in rows]
        for k, (box, words) in enumerate(rows):
            m = PAGE_NUMBER.match("".join(t for _, t in words)) if len(words) <= 3 else None
            if m and (box[1] > H * (1 - PAGE_BAND) or box[3] < H * PAGE_BAND):
                doc.labels[p] = m.group(1)
                counts["page numbers"] += 1
                continue
            # a number keeps its place only in a row of several numbers (a table row): there it
            # tells which of three equal cells went; in running text it would make reflow a change.
            # A row with one number between rows of several is a table row too: a cell that says
            # "Not measured" must not take the place away from the number beside it.
            table = nums[k] >= 2 or (nums[k] == 1 and any(0 <= j < len(nums) and nums[j] >= 2 for j in (k - 1, k + 1)))
            doc.rows.append((p, box))
            # numbers, or words in cells ("Supply  Checked  Accepted"), or a label and one cell in rows
            # next to each other ("Supply  112"): running text has no gap that wide inside a line
            if row_cell[k] is not None:            # a line of a cell of a table row
                doc.cells[len(doc.rows) - 1] = (p, row_cell[k])
            if (table or gaps[k] >= 2 or row_cell[k] is not None
                    or (gaps[k] == 1 and any(0 <= j < len(gaps) and gaps[j] >= 1 for j in (k - 1, k + 1)))):
                doc.table_rows.add(len(doc.rows) - 1)
            for wbox, t in sorted(words, key=lambda w: w[0][0]):
                b = round(wbox[0] / (NUMBER_BUCKET * h)) if table and NUMBER.match(t) else None
                doc.words.append(Word(p, wbox, t, len(doc.rows) - 1, b))
    i, ws = 0, doc.words
    while i < len(ws):
        w = ws[i]
        nxt = ws[i + 1] if i + 1 < len(ws) else None
        # words are stored row by row, so a word whose next word is on another row ends its row
        if nxt and nxt.row != w.row and len(w.text) > 1 and w.text.endswith("-") and nxt.text[:1].isalpha():
            doc.units.append(Unit(w.text[:-1] + nxt.text, [i, i + 1]))
            i += 2
            continue
        doc.units.append(Unit(f"{w.text}@{w.bucket}" if w.bucket is not None else w.text, [i]))
        i += 1


def text(doc: Doc, units) -> str:
    return " ".join(doc.words[w].text for u in units for w in doc.units[u].words)


def flat(doc: Doc, units) -> str:
    return re.sub(r"\s+", "", "".join(doc.words[w].text for u in units for w in doc.units[u].words))


def height(doc: Doc, u: int) -> float:
    ws = doc.units[u].words
    return sum(doc.words[w].box[3] - doc.words[w].box[1] for w in ws) / len(ws)


# ---------------------------------------------------------------------------------------------
# 6-7 align and classify

def classify(A: Doc, B: Doc, counts: Counter) -> list:
    ops = difflib.SequenceMatcher(None, [u.token for u in A.units], [u.token for u in B.units],
                                  autojunk=False).get_opcodes()
    ra, rb = [], []                 # runs: [op, start, end, position in the other document, used]
    for k, (tag, i0, i1, j0, j1) in enumerate(ops):
        if tag == "equal":
            continue
        if tag == "replace" and flat(A, range(i0, i1)) == flat(B, range(j0, j1)):
            counts["spacing-only runs"] += 1
            continue
        if i1 > i0:
            ra.append([k, i0, i1, j0, False])
        if j1 > j0:
            rb.append([k, j0, j1, i0, False])
    changes = []

    # moved: a window of removed runs and a window of added runs with the same text, without spaces
    index: dict = {}
    for s in range(len(rb)):
        joined = ""
        for e in range(s, min(s + MAX_WINDOW, len(rb))):
            joined += flat(B, range(rb[e][1], rb[e][2]))
            index.setdefault(joined, []).append((s, e))
    cands = []
    for s in range(len(ra)):
        joined = ""
        for e in range(s, min(s + MAX_WINDOW, len(ra))):
            joined += flat(A, range(ra[e][1], ra[e][2]))
            if joined in index:
                cands.append((len(joined), s, e, joined))
    for _, s, e, joined in sorted(cands, key=lambda c: -c[0]):
        if any(r[4] for r in ra[s:e + 1]):
            continue
        n_words = sum(r[2] - r[1] for r in ra[s:e + 1])
        best = None
        for s2, e2 in index[joined]:
            if any(r[4] for r in rb[s2:e2 + 1]):
                continue
            dist = abs(ra[s][3] - rb[s2][1])
            if n_words < SHORT_MOVE and dist > NEAR:
                continue
            if best is None or dist < best[0]:
                best = (dist, s2, e2)
        if best:
            _, s2, e2 = best
            for r in ra[s:e + 1] + rb[s2:e2 + 1]:
                r[4] = True
            changes.append(Change("moved", [u for r in ra[s:e + 1] for u in range(r[1], r[2])],
                                  [u for r in rb[s2:e2 + 1] for u in range(r[1], r[2])]))

    # removed, added, replaced: what is left of each changed run
    left: dict = {}
    for r in ra:
        if not r[4]:
            left.setdefault(r[0], [None, None])[0] = r
    for r in rb:
        if not r[4]:
            left.setdefault(r[0], [None, None])[1] = r
    for k, (x, y) in sorted(left.items()):
        _, i0, i1, j0, j1 = ops[k]
        if x and y:
            changes.append(Change("replaced", list(range(i0, i1)), list(range(j0, j1))))
        elif x:
            changes.append(Change("removed", list(range(i0, i1)), b_at=j0 if B.units else None))
        else:
            changes.append(Change("added", b=list(range(j0, j1)), a_at=i0 if A.units else None))

    # resized: equal words whose height changed
    for tag, i0, i1, j0, j1 in ops:
        if tag != "equal":
            continue
        cur = None
        for d in range(i1 - i0):
            ha, hb = height(A, i0 + d), height(B, j0 + d)
            if ha > 0 and abs(hb / ha - 1) > RESIZE:
                if cur and cur.a[-1] == i0 + d - 1:
                    cur.a.append(i0 + d)
                    cur.b.append(j0 + d)
                else:
                    cur = Change("resized", [i0 + d], [j0 + d], note=f"height {ha:.1f} → {hb:.1f} pt")
                    changes.append(cur)
    return changes


def images(doc: Doc, tmp: Path) -> None:
    """Embedded images, each with its page, box and content hash, from pdftohtml -xml."""
    out = Path(tempfile.mkdtemp(prefix="images-", dir=tmp))
    out.mkdir(exist_ok=True)
    run(["pdftohtml", "-xml", "-zoom", "1", "-q", "-nodrm", str(doc.path), str(out / "p")], doc.name)
    xml = (out / "p.xml").read_text(errors="replace")
    for pm in re.finditer(r'<page number="(\d+)"(.*?)</page>', xml, re.S):
        for im in re.finditer(r'<image top="([-\d.]+)" left="([-\d.]+)" width="([\d.]+)" height="([\d.]+)" src="([^"]+)"', pm.group(2)):
            top, lft, w, h = (float(v) for v in im.group(1, 2, 3, 4))
            src = Path(im.group(5))
            src = src if src.is_absolute() else out / src.name
            if src.exists():
                doc.images.append((int(pm.group(1)) - 1, (lft, top, lft + w, top + h),
                                   hashlib.sha256(src.read_bytes()).hexdigest(), src))


def image_changes(A: Doc, B: Doc) -> list:
    """An image whose content is on one side only. A gone image and a new image at most
    IMAGE_PAGES pages apart are paired, nearest first: a pair is an image replaced; the rest were
    removed or added. (Pairing in document order can pair an old figure with a new figure many
    pages away.)"""
    ca, cb = Counter(im[2] for im in A.images), Counter(im[2] for im in B.images)
    gone, new = [], []
    for p, box, h, src in A.images:
        if cb[h] > 0:
            cb[h] -= 1
        else:
            gone.append(((p, box), src))
    for p, box, h, src in B.images:
        if ca[h] > 0:
            ca[h] -= 1
        else:
            new.append(((p, box), src))
    pairs = sorted((abs(g[0][0] - n[0][0]), i, j) for i, g in enumerate(gone) for j, n in enumerate(new)
                   if abs(g[0][0] - n[0][0]) <= IMAGE_PAGES)
    used_g, used_n, out = set(), set(), []
    for _, i, j in pairs:
        if i not in used_g and j not in used_n:
            used_g.add(i)
            used_n.add(j)
            out.append(Change("image", a_box=gone[i][0], b_box=new[j][0], note="replaced",
                              a_img=gone[i][1], b_img=new[j][1]))
    out += [Change("image", a_box=g, note="removed", a_img=s) for i, (g, s) in enumerate(gone) if i not in used_g]
    out += [Change("image", b_box=n, note="added", b_img=s) for j, (n, s) in enumerate(new) if j not in used_n]
    return out


# ---------------------------------------------------------------------------------------------
# 8 group the changes into places

def spot(doc: Doc, units: list, at, box) -> list:
    """The changed area on one side, per page: (page, x0, y0, x1, y1). Its width is the width of
    the rows it is on, so that a crop shows the whole column."""
    if box:
        return [(box[0], *box[1])]
    idx = units or ([min(at, len(doc.units) - 1)] if at is not None else [])
    per: dict = {}
    for u in idx:
        for w in doc.units[u].words:
            wd = doc.words[w]
            rb = doc.rows[wd.row][1]
            x0, y0, x1, y1 = per.get(wd.page, (rb[0], wd.box[1], rb[2], wd.box[3]))
            per[wd.page] = (min(x0, rb[0]), min(y0, wd.box[1]), max(x1, rb[2]), max(y1, wd.box[3]))
    return [(p, *b) for p, b in sorted(per.items())]


def _near(doc: Doc, s1: list, s2: list) -> bool:
    if len(s1) != 1 or len(s2) != 1 or s1[0][0] != s2[0][0]:
        return False
    (p, ax0, ay0, ax1, ay1), (_, bx0, by0, bx1, by1) = s1[0], s2[0]
    return ax0 < bx1 and bx0 < ax1 and max(by0 - ay1, ay0 - by1) <= PLACE_GAP * doc.h(p)


# "Table 1: …", "Fig. 2. …", "TABLE IV": the number ends with punctuation or the line ("Table 1 gives …" is a sentence)
CAPTION = re.compile(r"^(table|tab\.|figure|fig\.|표|그림)\s*[\dIVX]+[a-z]?\s*([:.|—–-]|$)", re.IGNORECASE)


def _row_texts(doc: Doc) -> dict:
    """Row index -> the text of the row, made once per document."""
    if not hasattr(doc, "row_texts"):
        per: dict = {}
        for wd in doc.words:
            per.setdefault(wd.row, []).append(wd.text)
        doc.row_texts = {r: " ".join(ws) for r, ws in per.items()}
    return doc.row_texts


def _compact_table(doc: Doc, p: int, rows: list, y0: float, y1: float) -> bool:
    """Recognize captioned compact tables whose body text closes the column gap.

    Two rows must retain separate cells at the same column starts. This affects context only.
    """
    h = doc.h(p)
    texts = _row_texts(doc)
    captions = [(i, b) for i, b in rows if b[3] <= y0 and y0 - b[3] <= TABLE_REACH * h
                and (m := CAPTION.match(texts.get(i, "")))
                and m.group(1).lower() in ("table", "tab.", "표")]
    if not captions:
        return False
    _, caption = captions[-1]
    candidates = [(i, b) for i, b in rows if caption[3] <= b[1] < y1]
    edge, spans = caption[3], []
    words = {}
    for word in doc.words:
        if word.page == p:
            words.setdefault(word.row, []).append(word.box)
    for i, b in candidates:
        if b[1] - edge > 3 * TABLE_GAP * h:
            return False
        edge = max(edge, b[3])
        cells = _cell_spans(words.get(i, []), h)
        if len(cells) < 2:
            continue
        starts = [left for left, _ in cells]
        if any(len(old) == len(starts) and all(abs(a - b) <= h for a, b in zip(old, starts))
               for old in spans):
            return True
        spans.append(starts)
    return False


def _grow(doc: Doc, p: int, box: tuple, table: bool) -> tuple:
    """(crop, context crops). The crop is in whole rows, as wide as its rows, so that no line is cut. The crop of
    a table row also takes the rows near it, across small gaps, and as wide as they are: the column
    headings and the caption, which say what a number in the row means. It stops after a caption
    ("Table 1: …"). When the table goes on past TABLE_REACH, its far end is found, and the rows
    there without numbers (caption, headings, notes) become a context crop: [("above", box)]."""
    x0, y0, x1, y1 = box
    h = doc.h(p)
    rows = sorted(((i, b) for i, (q, b) in enumerate(doc.rows) if q == p and b[0] < x1 and x0 < b[2]),
                  key=lambda r: r[1][1])
    for _, b in rows:
        if b[1] < y1 and y0 < b[3]:
            y0, y1 = min(y0, b[1]), max(y1, b[3])
    mates = {doc.cells[i] for i, b in rows if b[1] < y1 and y0 < b[3] and i in doc.cells}
    if mates:                                      # the other cells of the table row: the condition
        for i, c in doc.cells.items():             # beside an edited action
            if c in mates:
                b = doc.rows[i][1]
                x0, y0, x1, y1 = min(x0, b[0]), min(y0, b[1]), max(x1, b[2]), max(y1, b[3])
        rows = sorted(((i, b) for i, (q, b) in enumerate(doc.rows) if q == p and b[0] < x1 and x0 < b[2]),
                      key=lambda r: r[1][1])
    for _, b in rows:                              # and whole lines: a short last line of a paragraph
        if b[1] < y1 and y0 < b[3]:                # must not cut the line above it
            x0, x1 = min(x0, b[0]), max(x1, b[2])
    W, H = doc.sizes[p]
    pad = 0.15 * h
    context = []
    if table or _compact_table(doc, p, rows, y0, y1):
        texts = _row_texts(doc)
        # the rows of the table: rows of several numbers, and rows in cells ("Supply  112")
        number_rows = {wd.row for wd in doc.words if wd.bucket is not None}
        numeric = number_rows | doc.table_rows
        captions = set()                           # the rows of each caption: a caption line that does not
        for k, (i, _) in enumerate(rows):          # end with a full stop or a colon goes on, up to 3 lines
            if CAPTION.match(texts.get(i, "")):
                for j, _ in rows[k:k + 3]:
                    captions.add(j)
                    if texts.get(j, "").rstrip().endswith((".", ":")):
                        break

        def next_table(b: tuple) -> bool:
            """A caption under a table with table rows right under it introduces the next table."""
            after = [r for r in rows if r[1][1] >= b[3]][:3]
            return (bool(after) and after[0][1][1] - b[3] <= 3 * TABLE_GAP * h
                    and sum(1 for j, _ in after if j in numeric) >= 2)

        # Wrapped headings occupy the data columns, regardless of text alignment.
        # A caption at either end identifies the table.
        words_by_row: dict = {}
        for word in doc.words:
            if word.page == p:
                words_by_row.setdefault(word.row, []).append(word.box)

        headings = set()
        for k, (i, b) in enumerate(rows):
            if i not in numeric or not k:
                continue
            previous = rows[k - 1][0]
            # Wide spaces also classify headings as table rows. Start again at the first row with numbers.
            if previous in numeric and (i not in number_rows or previous in number_rows):
                continue
            spans = _cell_spans(words_by_row.get(i, []), h)
            if len(spans) < 2:
                continue
            edges = [float("-inf")] + [(a[1] + c[0]) / 2 for a, c in zip(spans, spans[1:])] + [float("inf")]
            candidates, matched, edge, captioned = [], set(), b[1], False
            for j, above in reversed(rows[:k]):
                if edge - above[3] > 3 * TABLE_GAP * h or j in number_rows:
                    break
                if j in captions:
                    captioned = True
                    break
                occupied = set()
                for left, right in _cell_spans(words_by_row.get(j, []), h):
                    columns = {n for n in range(len(spans)) if edges[n] - h <= left and right <= edges[n + 1] + h}
                    if len(columns) != 1:
                        break
                    occupied.update(columns)
                else:
                    candidates.append(j)
                    matched.update(occupied)
                    edge = above[1]
                    continue
                break
            if not captioned:
                edge = b[3]
                for j, below in rows[k + 1:]:
                    if below[1] - edge > 3 * TABLE_GAP * h:
                        break
                    if j in captions:
                        captioned = not next_table(below)
                        break
                    if j not in numeric:
                        break
                    edge = max(edge, below[3])
            if captioned and len(matched) >= 2:
                headings.update(candidates)
        for up in (True, False):
            edge = y0 if up else y1
            run = []                               # the rows of the table past the crop, nearest first
            in_caption = False                     # going up through the lines of a caption to its first
            for i, b in (reversed([r for r in rows if r[1][3] <= y0]) if up else [r for r in rows if r[1][1] >= y1]):
                gap = edge - b[3] if up else b[1] - edge
                caption = i in captions            # any line of a caption
                first = bool(CAPTION.match(texts.get(i, "")))
                if in_caption:
                    if not caption or gap > TABLE_GAP * h:
                        break
                elif caption and not up and next_table(b):
                    break                          # table rows follow: the caption of the next table
                elif gap > TABLE_GAP * h and not ((caption or i in numeric or i in headings) and gap <= 3 * TABLE_GAP * h):
                    break                          # a caption, or the heading row, is often set a little apart
                run.append((i, b))
                edge = b[1] if up else b[3]
                if caption and (first or not up):
                    break
                in_caption = caption
            if not up and run and CAPTION.match(texts.get(run[-1][0], "")):
                k = next(n for n, r in enumerate(rows) if r[0] == run[-1][0])
                for j, c in rows[k + 1:k + 3]:     # the other lines of a caption under the table
                    if j not in captions:
                        break
                    run.append((j, c))
            near = [r for r in run if (y0 - r[1][1] if up else r[1][3] - y1) <= TABLE_REACH * h]
            left_out = run[len(near):]
            if not any(i in numeric and not CAPTION.match(texts.get(i, "")) for i, _ in left_out):
                if any(i in captions for i, _ in left_out):
                    near = run                     # no data row past the reach, up to the caption: all of it
                left_out = []
            for _, b in near:
                y0, y1, x0, x1 = min(y0, b[1]), max(y1, b[3]), min(x0, b[0]), max(x1, b[2])
            far = []
            body = 0                               # rows of the table taken, not counting the caption
            for i, b in reversed(left_out):        # from the far end of the table
                if i in captions or i in headings:
                    far.append(b)                  # the caption, also with numbers ("at 25 and 50 percent")
                    continue
                # above: the first two rows of the table are taken whatever they hold (headings, also in
                # two rows or as years), then rows without numbers. Below: only rows without numbers.
                if (i in numeric and not (up and body < 2)) or body == 4:
                    break
                far.append(b)
                body += 1
            if far:
                context.append(("above" if up else "below",
                                (min(b[0] for b in far), max(0, min(b[1] for b in far) - pad),
                                 max(b[2] for b in far), min(H, max(b[3] for b in far) + pad))))
    crop = (x0, max(0, y0 - pad), x1, min(H, y1 + pad))
    return crop, [(where, (min(crop[0], c[0]), c[1], max(crop[2], c[2]), c[3])) for where, c in context]


def group(A: Doc, B: Doc, changes: list) -> list:
    def key(c):
        if c.b:
            return (0, c.b[0])
        if c.b_at is not None:
            return (0, c.b_at)
        if c.b_box:
            return (1, c.b_box[0])
        return (2, c.a_box[0] if c.a_box else 0)
    places = []
    for c in sorted(changes, key=key):
        c.spots = {"a": spot(A, c.a, c.a_at, c.a_box), "b": spot(B, c.b, c.b_at, c.b_box)}
        last = places[-1].changes[-1] if places else None
        if (last and c.kind not in ("moved", "image", "box") and last.kind not in ("moved", "image", "box")
                and _near(A, last.spots["a"], c.spots["a"]) and _near(B, last.spots["b"], c.spots["b"])):
            places[-1].changes.append(c)
        else:
            places.append(Place([c]))
    for n, pl in enumerate(places, 1):
        pl.number = n
        # a table on one side is a table on both: "Not measured" has no number, the 212 after it has
        table = any(d.words[w].row in d.table_rows for c in pl.changes for d, us in ((A, c.a), (B, c.b))
                    for u in us for w in d.units[u].words)
        for side, doc in (("a", A), ("b", B)):
            per: dict = {}
            for c in pl.changes:
                for p, x0, y0, x1, y1 in c.spots[side]:
                    q = per.get(p, (x0, y0, x1, y1))
                    per[p] = (min(q[0], x0), min(q[1], y0), max(q[2], x1), max(q[3], y1))
            regions = []
            for p, (x0, y0, x1, y1) in sorted(per.items()):
                W, H = doc.sizes[p]
                m = CONTEXT * doc.h(p)
                box = (max(0, x0 - m / 2), max(0, y0 - m), min(W, x1 + m / 2), min(H, y1 + m))
                crop, context = _grow(doc, p, box, table)
                regions.append((p, crop))
                pl.context.setdefault(side, []).extend((p, where, c) for where, c in context)
            pl.regions[side] = regions
        ra, rb = pl.regions["a"], pl.regions["b"]
        if len(ra) == 1 and len(rb) == 1 and ra[0][0] == rb[0][0]:
            (p, a), (_, b) = ra[0], rb[0]
            near = 0.6 * A.h(p)
            # a change in one spot: one shared rectangle, so that both crops line up. Not when the
            # text around it moved (a table that moved up): the union would cut the lines of one side.
            if abs(a[1] - b[1]) < near and abs(a[3] - b[3]) < near and a[0] < b[2] and b[0] < a[2]:
                u = (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))
                pl.regions = {"a": [(p, u)], "b": [(p, u)]}
                for side in pl.context:            # the context crops as wide as the shared one
                    pl.context[side] = [(q, w, (min(c[0], u[0]), c[1], max(c[2], u[2]), c[3]))
                                        for q, w, c in pl.context[side]]
    return places


# ---------------------------------------------------------------------------------------------
# compare: steps 1 to 8, no rendering

def _in_place(A: Doc, B: Doc, c: Change) -> bool:
    """A move whose words all have the same text, page and place on both pages. Nothing moved on
    the page: only the reading order that pdftotext gave them changed (a footnote beside text that
    flows into the next column). The reader could see no change, so it is not reported."""
    if c.kind != "moved" or len(c.a) != len(c.b):
        return False
    wa = [A.words[w] for u in c.a for w in A.units[u].words]
    wb = [B.words[w] for u in c.b for w in B.units[u].words]
    return len(wa) == len(wb) and all(
        x.text == y.text and x.page == y.page and all(abs(p - q) <= 0.5 for p, q in zip(x.box, y.box))
        for x, y in zip(wa, wb))


def compare(before: str, after: str, tmp: Path, boxes: list = ()) -> Result:
    A, B = prepare(before, tmp), prepare(after, tmp)
    res = Result(A, B, versions=versions())
    if A.sha == B.sha and A.conversion == B.conversion:
        res.identical = True
        return res
    ca, cb = Counter(), Counter()
    with ThreadPoolExecutor(max_workers=4) as ex:     # four poppler runs at once
        for f in [ex.submit(read, A, ca), ex.submit(read, B, cb), ex.submit(images, A, tmp), ex.submit(images, B, tmp)]:
            f.result()
    res.counts = ca + cb
    res.changes = [c for c in classify(A, B, res.counts) if not _in_place(A, B, c)]
    res.changes += image_changes(A, B)
    extra = []
    for label, sa, sb in boxes:
        ga, gb = _box_arg(sa, A), _box_arg(sb, B)
        extra.append(Change("box", a_box=ga, b_box=gb, note=label))
    res.places = group(A, B, res.changes + extra)
    return res


def _box_arg(s: str, doc: Doc) -> tuple:
    number = r"(\d+(?:\.\d+)?|\.\d+)"
    m = re.fullmatch(r"(\d+):" + ",".join([number] * 4), s)
    if not m or not 1 <= int(m.group(1)) <= len(doc.sizes):
        raise Fail(f"--box {s}: expected PAGE:x0,y0,x1,y1 in points from the top left, page 1 to {len(doc.sizes)}")
    page = int(m.group(1)) - 1
    box = tuple(float(v) for v in m.group(2, 3, 4, 5))
    width, height = doc.sizes[page]
    if not (0 <= box[0] < box[2] <= width and 0 <= box[1] < box[3] <= height):
        raise Fail(f"--box {s}: the box must have positive width and height and stay inside the page.")
    return page, box


# ---------------------------------------------------------------------------------------------
# 9 render

@functools.lru_cache(maxsize=None)
def font(size: int):
    for f in FONTS:
        if Path(f).exists():
            try:
                return ImageFont.truetype(f, size)
            except OSError:
                pass
    return ImageFont.load_default()


def ascii_if_no_font(s: str) -> str:
    return s if any(Path(f).exists() for f in FONTS) else s.encode("ascii", "replace").decode()


class Pages:
    """Page renders of one document at WORD_PX, made in parallel, decoded on demand (a few kept)."""

    def __init__(self, doc: Doc, pages: set, tmp: Path, tag: str):
        self.doc, self.files, self.dpi, self.cache, self.lock = doc, {}, {}, OrderedDict(), threading.Lock()
        jobs = []
        for p in sorted(pages):
            self.dpi[p] = max(20, min(300, round(72 * WORD_PX / doc.h(p))))
            self.files[p] = tmp / f"{tag}_{p}"
            jobs.append(["pdftoppm", "-r", str(self.dpi[p]), "-f", str(p + 1), "-l", str(p + 1), "-png",
                         "-singlefile", str(doc.path), str(self.files[p])])
        with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as ex:
            list(ex.map(lambda c: run(c, doc.name), jobs))

    def get(self, p: int) -> Image.Image:
        """A decoded page. Images are made in several threads; a page is only read from."""
        with self.lock:
            if p in self.cache:
                self.cache.move_to_end(p)
                return self.cache[p]
        im = Image.open(f"{self.files[p]}.png").convert("RGB")
        with self.lock:
            self.cache[p] = im
            while len(self.cache) > 16:
                self.cache.popitem(last=False)
        return im


def image_area(c: Change) -> tuple | None:
    """For a replaced image of the same size: the area where the two images differ strongly, as
    fractions of the width and the height of the image, with a small margin. Each colour channel
    counts alone: yellow on white is a small change in grey and a large one in blue. Also sets
    c.faint_outside to the largest difference (of 255) of a pixel outside that area. None when the sizes differ or
    the images differ only in faint colours."""
    if hasattr(c, "area"):
        return c.area
    c.area, c.faint_outside = None, 0
    try:
        a, b = (Image.open(f).convert("RGB") for f in (c.a_img, c.b_img))
    except (OSError, TypeError, AttributeError):
        return None
    if a.size == b.size:
        red, green, blue = ImageChops.difference(a, b).split()
        diff = ImageChops.lighter(ImageChops.lighter(red, green), blue)   # the largest channel difference
        box = diff.point(lambda v: 255 if v > 40 else 0).getbbox()
        if box:
            pad = max(6, round(0.03 * max(a.size)))
            r = (max(0, box[0] - pad), max(0, box[1] - pad), min(a.width, box[2] + pad), min(a.height, box[3] + pad))
            c.area = (r[0] / a.width, r[1] / a.height, r[2] / a.width, r[3] / a.height)
            outside = diff.copy()
            outside.paste(0, r)
            c.faint_outside = outside.getextrema()[1]   # 0: every pixel outside the frame is the same
    return c.area


def marks(res: Result, side: str, moved: dict | None = None) -> dict:
    """Marks per page of one side: (box, style). Words of a removed or added run that only moved
    (moved_parts) are marked as moved."""
    doc = res.a if side == "a" else res.b
    out: dict = {}
    moved = moved or {}
    for c in res.changes + [c for pl in res.places for c in pl.changes if c.kind == "box"]:
        units = c.a if side == "a" else c.b
        at = c.a_at if side == "a" else c.b_at
        box = c.a_box if side == "a" else c.b_box
        style = {"removed": "del", "added": "add", "replaced": "del" if side == "a" else "add",
                 "moved": "move", "resized": "resize", "image": "image", "box": "box"}[c.kind]
        if box:
            r = box[1]
            area = image_area(c) if c.kind == "image" and c.note == "replaced" else None
            if area:                                   # the frame goes round the area that differs
                w, h = r[2] - r[0], r[3] - r[1]
                r = (r[0] + area[0] * w, r[1] + area[1] * h, r[0] + area[2] * w, r[1] + area[3] * h)
            out.setdefault(box[0], []).append((r, style, c.note if c.kind == "box" else ""))
        only = moved.get(id(c), (set(), set()))[0 if side == "a" else 1]
        for u in units:
            for w in doc.units[u].words:
                out.setdefault(doc.words[w].page, []).append((doc.words[w].box, "move" if u in only else style, ""))
        if not units and at is not None and c.kind in ("removed", "added"):
            # a caret where the text went, or where it was added, at the left of the next word
            # (at the right of the last word when the change is at the very end)
            w = doc.words[doc.units[min(at, len(doc.units) - 1)].words[0 if at < len(doc.units) else -1]]
            x = w.box[0] if at < len(doc.units) else w.box[2]
            out.setdefault(w.page, []).append(((x, w.box[1], x, w.box[3]), "caret_" + ("del" if c.kind == "removed" else "add"), ""))
    return {p: _merge(v) for p, v in out.items()}


def _merge(items: list) -> list:
    """Neighbouring word marks of one kind on one row as one mark: a moved sentence gets one
    outline, a removed one a single line through it."""
    out = []
    for box, st, label in items:
        if out and st in ("del", "add", "move") and out[-1][1] == st:
            pb, h = out[-1][0], box[3] - box[1]
            if abs(pb[1] - box[1]) < 0.5 * h and -0.2 * h <= box[0] - pb[2] < 1.5 * h:
                out[-1] = ((pb[0], min(pb[1], box[1]), box[2], max(pb[3], box[3])), st, label)
                continue
        out.append((box, st, label))
    return out


def draw(img: Image.Image, page_marks: list, k: float, ox: float = 0, oy: float = 0) -> Image.Image:
    over = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(over)
    lw = max(1, round(k * 1.2))
    for box, style, label in page_marks:
        x0, y0, x1, y1 = box[0] * k - ox, box[1] * k - oy, box[2] * k - ox, box[3] * k - oy
        if x1 < 0 or y1 < 0 or x0 > img.width or y0 > img.height:
            continue
        if style.startswith("caret_"):
            c = COLOR[style[6:]]
            d.line([(x0 - lw, y0 - 2 * lw), (x0 - lw, y1 + 2 * lw)], fill=c + (255,), width=max(2, 2 * lw))
            d.polygon([(x0 - 5 * lw, y1 + 5 * lw), (x0 + 3 * lw, y1 + 5 * lw), (x0 - lw, y1 + lw)], fill=c + (255,))
        elif style == "del":                          # struck through
            c = COLOR[style]
            d.rectangle([x0 - lw, y0 - lw, x1 + lw, y1 + lw], fill=c + (60,))
            ym = (y0 + y1) / 2
            d.line([(x0 - lw, ym), (x1 + lw, ym)], fill=c + (190,), width=max(1, lw))   # thin: the word stays readable
        elif style == "add":                          # underlined
            c = COLOR[style]
            d.rectangle([x0 - lw, y0 - lw, x1 + lw, y1 + lw], fill=c + (60,))
            d.line([(x0 - lw, y1 + 2 * lw), (x1 + lw, y1 + 2 * lw)], fill=c + (255,), width=max(2, 2 * lw))
        elif style == "move":                         # outlined
            c = COLOR[style]
            d.rectangle([x0 - lw, y0 - lw, x1 + lw, y1 + lw], fill=c + (45,), outline=c + (255,), width=max(2, lw))
        elif style == "image":                        # a thick frame
            c = COLOR[style]
            d.rectangle([x0 - 2 * lw, y0 - 2 * lw, x1 + 2 * lw, y1 + 2 * lw], outline=c + (255,), width=max(4, 3 * lw))
        else:
            c = COLOR[style]
            d.rectangle([x0 - 2 * lw, y0 - 2 * lw, x1 + 2 * lw, y1 + 2 * lw], outline=c + (255,), width=max(2, 2 * lw))
            if label:
                d.text((x0, y0 - 4 * lw), label, fill=c + (255,), font=font(max(12, round(12 * k))), anchor="lb")
    return Image.alpha_composite(img.convert("RGBA"), over).convert("RGB")


def _stack(ims: list) -> Image.Image:
    if not ims:
        blank = Image.new("RGB", (200, 60), (235, 235, 235))
        ImageDraw.Draw(blank).text((10, 20), "(nothing on this side)", fill=(110, 110, 110), font=font(16))
        return blank
    W, H = max(i.width for i in ims), sum(i.height for i in ims) + GAP_PX * (len(ims) - 1)
    out = Image.new("RGB", (W, H), (200, 200, 200))
    y = 0
    for i in ims:
        out.paste(i, (0, y))
        y += i.height + GAP_PX
    return out


def _fit(im: Image.Image, s: float) -> Image.Image:
    # a box filter: for a reduction it is as sharp as Lanczos on text, and several times faster
    if s >= 0.999:
        return im
    resized = im.resize((max(1, round(im.width * s)), max(1, round(im.height * s))), Image.BOX)
    if "report_text" in im.info:
        resized.info["report_text"] = [(x * s, y * s, size * s, value, width * s)
                                       for x, y, size, value, width in im.info["report_text"]]
    return resized


def _skipped(width: int) -> Image.Image:
    """The grey strip between a table's caption and headings and its changed rows."""
    im = Image.new("RGB", (width, 44), (232, 232, 236))
    text = "rows of the table not shown"
    _tdraw(ImageDraw.Draw(im), max(8, (width - _tw(text, 22)) / 2), 8, text, 22, NEUTRAL)
    return im


def place_image(pl: Place, res: Result, pages: dict, mk: dict) -> Image.Image:
    """Before beside after, or before above after when the words would be smaller than MIN_WORD_PX
    side by side. Each side has a neutral label; the heading of the place is drawn above it."""
    sides = []
    for side, doc in (("a", res.a), ("b", res.b)):
        crops = []
        for p, region in pl.regions[side]:
            pg, k = pages[side].get(p), pages[side].dpi[p] / 72

            def cut(box):
                r = (round(box[0] * k), round(box[1] * k), round(box[2] * k), round(box[3] * k))
                return draw(pg.crop(r), mk[side].get(p, []), k, r[0], r[1])
            main = cut(region)
            context = [(w, cut(c)) for q, w, c in pl.context.get(side, []) if q == p]
            above = [im for w, im in context if w == "above"]
            below = [im for w, im in context if w == "below"]
            if above or below:
                strip = _skipped(main.width)
                main = _vstack(*above, *([strip] if above else []), main, *([strip] if below else []), *below, gap=0)
            crops.append(main)
        sides.append(_stack(crops))
    a, b = sides
    s = min(1.0, (CONTENT_W - GAP_PX) / (a.width + b.width))
    beside = WORD_PX * s >= MIN_WORD_PX
    if not beside:
        s = min(1.0, CONTENT_W / max(a.width, b.width))
    a, b = _fit(a, s), _fit(b, s)
    head = 46
    if beside:
        half = (CONTENT_W - GAP_PX) // 2
        wide = a.width + b.width + GAP_PX > CONTENT_W or max(a.width, b.width) > half
        xb = a.width + GAP_PX if wide else half + GAP_PX
        W, H = (xb + b.width), head + max(a.height, b.height)
        pos = [(0, head), (xb, head)]
    else:
        W, H = max(a.width, b.width), 2 * head + a.height + b.height + GAP_PX // 2
        pos = [(0, head), (0, 2 * head + a.height + GAP_PX // 2)]
    out = Image.new("RGB", (W + 2, H + 2), "white")
    d = ImageDraw.Draw(out)
    out.labels = []                                # (x, top, bottom, name): repeated on a next page
    for (x, y), im, name in ((pos[0], a, "BEFORE"), (pos[1], b, "AFTER")):
        out.paste(im, (x + 1, y))
        d.rectangle([x, y - 1, x + im.width + 1, y + im.height], outline=(190, 190, 190), width=2)
        _tdraw(d, x, y - head + 6, name, 26, NEUTRAL, bold=True)
        out.labels.append((x, y, y + im.height, name))
    return out


def overview_pairs(res: Result) -> list:
    """The page pairs to show, one overview each, in the order of the places: the k-th before page
    of a place with its k-th after page, so that every page with a changed region is shown, also
    the second page of a place that runs across a page break."""
    pairs: "OrderedDict" = OrderedDict()
    for pl in res.places:
        ra, rb = [p for p, _ in pl.regions["a"]], [p for p, _ in pl.regions["b"]]
        for k in range(max(len(ra), len(rb))):
            pa = ra[min(k, len(ra) - 1)] if ra else None
            pb = rb[min(k, len(rb) - 1)] if rb else None
            pairs.setdefault((pa, pb), None)
    return list(pairs)


def overview(res: Result, pages: dict, mk: dict, pa, pb) -> Image.Image:
    """Both pages faded, each place at full contrast, boxed and numbered."""
    head = 70
    panel_w, panel_h = (MAX_PX - 3 * GAP_PX) // 2, MAX_PX - head - GAP_PX
    panels = []
    for side, p, doc in (("a", pa, res.a), ("b", pb, res.b)):
        if p is None:
            panels.append((Image.new("RGB", (panel_w // 2, panel_w // 2), (225, 225, 225)), 0, None))
            continue
        pg, k = pages[side].get(p), pages[side].dpi[p] / 72
        s = min(panel_w / pg.width, panel_h / pg.height)
        small = draw(_fit(pg, s), mk[side].get(p, []), k * s)
        faded = Image.blend(small, Image.new("RGB", small.size, "white"), 0.55)
        for pl in res.places:
            for q, (x0, y0, x1, y1) in pl.regions[side]:
                if q == p:
                    r = tuple(round(v * k * s) for v in (x0, y0, x1, y1))
                    faded.paste(small.crop(r), r[:2])
        panels.append((faded, k * s, p))
    W = sum(im.width for im, _, _ in panels) + 3 * GAP_PX
    H = head + max(im.height for im, _, _ in panels) + GAP_PX
    sheet = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(sheet)
    x = GAP_PX
    for (im, ks, p), side, doc, name in zip(panels, ("a", "b"), (res.a, res.b), ("BEFORE", "AFTER")):
        sheet.paste(im, (x, head))
        d.rectangle([x - 1, head - 1, x + im.width, head + im.height], outline=(190, 190, 190), width=2)
        _tdraw(d, x, head - 46, name, 26, NEUTRAL, bold=True)
        if p is not None:
            for pl in res.places:
                for q, (x0, y0, x1, y1) in pl.regions[side]:
                    if q == p:
                        r = [x + x0 * ks, head + y0 * ks, x + x1 * ks, head + y1 * ks]
                        d.rectangle(r, outline=NEUTRAL, width=4)
                        tw = _tw(str(pl.number), 26)
                        d.rectangle([r[0], r[1] - 36, r[0] + tw + 16, r[1]], fill=NEUTRAL)
                        _tdraw(d, r[0] + 8, r[1] - 34, str(pl.number), 26, (255, 255, 255), bold=True)
        x += im.width + GAP_PX
    return sheet


# ---------------------------------------------------------------------------------------------
# 10 write

def _pg(doc: Doc, p: int) -> str:
    """A page for the list: its printed number with its index in brackets, "i (1)", or the index."""
    lab = doc.labels.get(p)
    return f"{lab} ({p + 1})" if lab and lab != str(p + 1) else str(p + 1)


def report(res: Result, exps: dict | None = None) -> str:
    """The list for the agent that runs the tool: the two files, then one line per place with tabs
    between the fields, then what was left out. It is short on purpose: the agent reads it to give
    one reason per place, and does not need to open the report."""
    A, B = res.a, res.b
    lines = [f"{tag}\t{d.name}\t{d.npages} page{'s' if d.npages != 1 else ''}" for tag, d in (("before", A), ("after", B))]
    for tag, doc in (("before", A), ("after", B)):
        if getattr(doc, "conversion", ""):
            lines.append(f"{tag} conversion\t{doc.conversion}\trendered PDF SHA-256 {doc.pdf_sha}")
    if res.identical:
        return "\n".join(lines + ["the inputs are identical"]) + "\n"
    if A.npages != B.npages:
        lines.append(f"page count changed: {A.npages} → {B.npages}")
    if not res.places:
        lines.append("no change in the words or the embedded images")
    else:
        exps = exps if exps is not None else explain(res)
        lines.append("place\tbefore page\tafter page\tchange\tbefore text\tafter text")
        for pl in res.places:
            ex = exps[pl.number]
            pa = ", ".join(_pg(A, p) for p, _ in pl.regions["a"]) or "-"
            pb = ", ".join(_pg(B, p) for p, _ in pl.regions["b"]) or "-"
            lines.append("\t".join([str(pl.number), pa, pb, ex.change, ex.before, ex.after]).rstrip("\t"))
    c = res.counts
    lines += [f"not marked: {c['spacing-only runs']} spacing-only run{'s' if c['spacing-only runs'] != 1 else ''}, "
              f"{c['page numbers']} page numbers, {c['running heads']} running-head rows, "
              f"{c['leader dots']} leader dots (both documents)",
              "not compared: changes in drawings that have no words"]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------------------------
# 11 explain each place in words

WORD_KINDS = ("removed", "added", "replaced")
VERDICT = ("words", "figure", "size", "box", "layout")
COUNT_PHRASE = {"words": "with changed words", "figure": "with a changed image", "size": "with changed sizes",
                "box": "marked by hand", "layout": "with moved text"}
WORD_HEADING = {"replaced": "Words replaced", "removed and added": "Words removed and words added",
                "removed": "Words removed", "added": "Words added", "spacing changed": "Spacing or punctuation changed"}
IMAGE_CHANGE = {"replaced": "image changed", "added": "image added", "removed": "image removed"}


@dataclass
class Explanation:
    verdict: str                                   # a key of VERDICT
    sentences: list = field(default_factory=list)
    why: str = ""                                  # --explain / --note: the agent's claim of why, or UNKNOWN
    heading: str = ""                              # what the tool found, in fixed words: "“36” became “37”"
    change: str = ""                               # the same as one word group for the list: "replaced"
    before: str = ""                               # short text of the place on each side, for the list
    after: str = ""

    @property
    def unknown(self) -> bool:
        return self.why.strip().rstrip(".").lower() == UNKNOWN


def _disp(s: str) -> str:
    """Math letters (𝜌, 𝑘, ℎ) as plain letters, which the explanation fonts can draw."""
    return "".join(unicodedata.normalize("NFKC", ch) if 0x1D400 <= ord(ch) <= 0x1D7FF or ch == "ℎ" else ch for ch in s)


def _q(s: str, n: int = 80) -> str:
    s = _disp(s)
    return "“" + (s if len(s) <= n else s[: n - 1] + "…") + "”"


def _nw(n: int) -> str:
    return f"{n} word{'s' if n != 1 else ''}"


def _clip(s: str, n: int = 48) -> str:
    """One field of the list: no tab or line break, at most n characters, cut at a space, with "…"
    where words were left out."""
    s = " ".join(_disp(s).split())
    if len(s) <= n:
        return s
    cut = s[: n - 1]
    return (cut[: cut.rfind(" ")] if " " in cut[n // 2:] else cut) + "…"


def moved_parts(res: Result) -> dict:
    """id(change) -> (removed units that only moved, added units that only moved, ids of the
    changes that hold them on the other side), for every word change. The text flow moves a
    paragraph past a table this way: its words come out as removed in one place and added in
    another, often with a new sentence or a caption in the same run, so step 6 finds no move.
    Here a run of at least MIN_MOVED_WORDS words and MIN_RELOCATE characters that a removed run
    and an added run share counts as moved: the report colours it blue and does not count it as
    an edit. Shorter shared runs ("Fig. 4", "[9]") are left as edits."""
    A, B = res.a, res.b
    word = [c for c in res.changes if c.kind in WORD_KINDS]

    def tok(doc, u):            # the words without the place of a number in a table row: a moved table keeps its words
        return "".join(doc.words[w].text for w in doc.units[u].words)
    ta = {id(c): [tok(A, u) for u in c.a] for c in word if c.a}
    tb = {id(c): [tok(B, u) for u in c.b] for c in word if c.b}
    out = {id(c): (set(), set(), set()) for c in word}

    def mark(c, mine, units, others, k):
        have = set(mine)
        for d in word:
            if d is c or id(d) not in others or not have & set(others[id(d)]):
                continue
            sm = difflib.SequenceMatcher(None, mine, others[id(d)], autojunk=False)
            for i, _, n in sm.get_matching_blocks():
                if n >= MIN_MOVED_WORDS and len("".join(mine[i:i + n])) >= MIN_RELOCATE:
                    out[id(c)][k].update(units[i:i + n])
                    out[id(c)][2].add(id(d))
    for c in word:
        if id(c) in ta:
            mark(c, ta[id(c)], c.a, tb, 0)
        if id(c) in tb:
            mark(c, tb[id(c)], c.b, ta, 1)
    # A gap of GAP_FILL words or fewer between two moved parts of one run, whose words the matched
    # runs also have, moved with them: a table cell such as "(deg)" or a word that the extractor
    # split differently breaks a block without being an edit.
    for c in word:
        for k, units, mine, others in ((0, c.a, ta.get(id(c)), tb), (1, c.b, tb.get(id(c)), ta)):
            m = out[id(c)][k]
            if not mine or not m:
                continue
            pools = ["".join(others.get(d, ())) for d in out[id(c)][2]]
            i = 0
            while i < len(units):
                if units[i] in m:
                    i += 1
                    continue
                j = i
                while j < len(units) and units[j] not in m:
                    j += 1
                gap = "".join(mine[i:j])
                if i > 0 and j < len(units) and j - i <= GAP_FILL and any(gap in pool for pool in pools):
                    m.update(units[i:j])
                i = j
    # A table that moves to another place can come out in another reading order (row by row on one
    # side, column by column on the other), so its words share no run of MIN_MOVED_WORDS. When the
    # words left over in a removed run and in an added run are mostly the same words, at least
    # BAG_MIN of them and BAG_SHARE of the smaller side, the shared words moved.
    left = {}
    for c in word:
        for k, units, mine in ((0, c.a, ta.get(id(c))), (1, c.b, tb.get(id(c)))):
            if mine:
                left[(id(c), k)] = [(u, t) for u, t in zip(units, mine) if u not in out[id(c)][k]]
    for c in word:
        for k in (0, 1):
            mine = left.get((id(c), k))
            if not mine:
                continue
            for d in word:
                theirs = left.get((id(d), 1 - k))
                if d is c or not theirs:
                    continue
                shared = Counter(t for _, t in mine) & Counter(t for _, t in theirs)
                n = sum(shared.values())
                if n >= BAG_MIN and n >= BAG_SHARE * min(len(mine), len(theirs)):
                    for u, t in mine:
                        if shared[t] > 0:
                            shared[t] -= 1
                            out[id(c)][k].add(u)
                    out[id(c)][2].add(id(d))
    # what is left of a replaced run on both sides is the same text without spaces: the extractor
    # split a word that a table had cut ("과수 원" for "과수원"), no edit
    for c in word:
        if c.kind == "replaced":
            ra = [u for u in c.a if u not in out[id(c)][0]]
            rb = [u for u in c.b if u not in out[id(c)][1]]
            if ra and rb and flat(A, ra) == flat(B, rb):
                out[id(c)][0].update(ra)
                out[id(c)][1].update(rb)
    return out


def _ends(doc: Doc, units, head: int = 12, tail: int = 6) -> str:
    """The words of a long run as its first and last words, so that a sentence can quote it."""
    ws = [doc.words[w].text for u in units for w in doc.units[u].words]
    if len(ws) <= head + tail + 2:
        return " ".join(ws)
    return " ".join(ws[:head]) + " … " + " ".join(ws[-tail:])


def _spot(res: Result, c: Change, ua: list, ub: list) -> tuple:
    """(kind, sentence) for one changed spot: what it was and what it became, in plain words and
    clean text. ua and ub are its removed and added units without the ones that only moved."""
    A, B = res.a, res.b
    a, b = text(A, ua), text(B, ub)
    if ua and ub:
        fa, fb = flat(A, ua), flat(B, ub)
        if re.sub(r"\d", "", fa) == re.sub(r"\d", "", fb):
            return "number", f"A number changed: {_q(a)} became {_q(b)}."
        if re.sub(r"[\W_]", "", fa) == re.sub(r"[\W_]", "", fb):
            return "spacing", f"Spacing or punctuation only: {_q(a)} became {_q(b)}."
        if len(ua) <= 8 and len(ub) <= 8:
            return "replacement", f"{_q(a)} became {_q(b)}."
        return "rewrite", (f"Rewritten, {_nw(len(ua))} as {_nw(len(ub))}: "
                           f"{_q(_ends(A, ua), 240)} became {_q(_ends(B, ub), 240)}.")
    if ua:
        return "removal", (f"Removed {_q(a)}." if len(ua) <= 12
                           else f"Removed {_nw(len(ua))}: {_q(_ends(A, ua), 240)}.")
    return "addition", (f"Added {_q(b)}." if len(ub) <= 12
                        else f"Added {_nw(len(ub))}: {_q(_ends(B, ub), 240)}.")


SPOT_NAMES = {"replacement": ("replacement", "replacements"), "rewrite": ("rewritten passage", "rewritten passages"),
              "addition": ("addition", "additions"), "removal": ("removal", "removals"),
              "number": ("number change", "number changes"),
              "spacing": ("spacing or punctuation fix", "spacing or punctuation fixes")}


def _summary(kinds: list) -> str:
    """'8 changes: 4 replacements, 3 additions and 1 removal.' in the order of SPOT_NAMES."""
    n = Counter(kinds)
    parts = [f"{n[k]} {SPOT_NAMES[k][n[k] != 1]}" for k in SPOT_NAMES if n[k]]
    listed = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    return f"{len(kinds)} changes: {listed}."


def _name(ex: Explanation, res: Result, pl: Place, edited: list, new_a: dict, new_b: dict, moved: dict) -> None:
    """The heading, the change and the short texts of a place, from what the tool found only: no
    word of the heading comes from the agent, so that a claim cannot rename a change."""
    A, B = res.a, res.b
    img = next((c for c in pl.changes if c.kind == "image"), None)
    box = next((c for c in pl.changes if c.kind == "box"), None)
    if img:
        ex.change = IMAGE_CHANGE[img.note]
        ex.heading = ex.change.capitalize()
    elif box:
        ex.change, ex.heading, ex.before, ex.after = "marked by hand", f"Marked by hand: {box.note}", box.note, box.note
    elif edited:
        spots = [(_spot(res, c, new_a[id(c)], new_b[id(c)])[0], new_a[id(c)], new_b[id(c)]) for c in edited]
        kinds = {k for k, _, _ in spots}
        if kinds <= {"spacing"}:
            ex.change = "spacing changed"
        elif kinds <= {"replacement", "number", "rewrite", "spacing"}:
            ex.change = "replaced"
        elif any(ua for _, ua, _ in spots) and any(ub for _, _, ub in spots):
            ex.change = "removed and added"
        else:
            ex.change = "removed" if any(ua for _, ua, _ in spots) else "added"
        ex.heading = WORD_HEADING[ex.change]
        if len(spots) == 1 and spots[0][0] in ("replacement", "number"):
            ex.heading = f"{_q(text(A, spots[0][1]), 40)} became {_q(text(B, spots[0][2]), 40)}"
        elif len(spots) == 1 and spots[0][0] == "rewrite":
            ex.heading = "Passage rewritten"
        ex.before = " / ".join(text(A, ua) for _, ua, _ in spots if ua)
        ex.after = " / ".join(text(B, ub) for _, _, ub in spots if ub)
    elif any(c.kind == "resized" for c in pl.changes):
        c = next(c for c in pl.changes if c.kind == "resized")
        ex.change, ex.heading, ex.before, ex.after = "resized", "Same words, another size", text(A, c.a), text(B, c.b)
    else:
        ex.change, ex.heading = "moved", "Same words, different position"
        ua = [u for c in pl.changes for u in (c.a if c.kind == "moved" else moved.get(id(c), (set(), set()))[0])]
        ub = [u for c in pl.changes for u in (c.b if c.kind == "moved" else moved.get(id(c), (set(), set()))[1])]
        ex.before, ex.after = text(A, sorted(ua)), text(B, sorted(ub))
    ex.before, ex.after = _clip(ex.before), _clip(ex.after)


def explain(res: Result, whys: dict | None = None, moved: dict | None = None) -> dict:
    """Place number -> Explanation: the agent's claim of why, from whys (the --explain file and
    --note; the tool cannot know a reason, and the claim can be "unknown"), a verdict, a heading
    and a short summary of what changed. The crops already show what changed, so the summary is
    one line and does not repeat the marked text."""
    moved = moved_parts(res) if moved is None else moved
    place_of = {id(c): pl.number for pl in res.places for c in pl.changes}
    out = {}
    for pl in res.places:
        kinds = {c.kind for c in pl.changes}
        words = [c for c in pl.changes if c.kind in WORD_KINDS]
        new_a = {id(c): [u for u in c.a if u not in moved[id(c)][0]] for c in words}
        new_b = {id(c): [u for u in c.b if u not in moved[id(c)][1]] for c in words}
        edited = [c for c in words if new_a[id(c)] or new_b[id(c)]]
        verdict = ("figure" if "image" in kinds else "box" if "box" in kinds else "words" if edited
                   else "size" if "resized" in kinds else "layout")
        ex = Explanation(verdict, why=(whys or {}).get(pl.number, ""))
        s = ex.sentences
        _name(ex, res, pl, edited, new_a, new_b, moved)
        for c in pl.changes:
            if c.kind == "image":
                s.append({"replaced": "The figure image changed.", "added": "A new figure image.",
                          "removed": "A figure image was removed."}[c.note])
                if c.note == "replaced":
                    area = image_area(c)
                    if area and c.faint_outside:
                        s.append(f"The frame shows the strong differences. Outside the frame, colours also differ, "
                                 f"by up to {c.faint_outside} of 255.")
                    elif area and (area[2] - area[0]) * (area[3] - area[1]) < 0.5:
                        s.append("Only the framed area of the image differs.")
            elif c.kind == "box":
                s.append(f"Marked by hand: “{c.note}”. visdiff does not compare the lines of a drawing.")
        edited.sort(key=lambda c: (c.b[0] if c.b else (c.b_at or 0), c.a[0] if c.a else (c.a_at or 0)))
        spots = [_spot(res, c, new_a[id(c)], new_b[id(c)]) for c in edited]
        if len(spots) == 1:
            s.append(spots[0][1])
        elif spots:
            s.append(_summary([k for k, _ in spots]))
        n_moved = sum(len(moved[id(c)][0]) + len(moved[id(c)][1]) for c in words)
        if n_moved:
            refs = sorted({place_of[d] for c in words for d in moved[id(c)][2]})
            where = ", ".join("this place" if r == pl.number else f"place {r}" for r in refs)
            s.append(f"{_nw(n_moved)} only moved: the other side has them at {where}.")
        exact = [c for c in pl.changes if c.kind == "moved"]
        if exact:
            s.append(f"{_nw(sum(len(c.b) for c in exact))} moved to another place in the reading order.")
        if verdict == "layout":
            s.append("The same words are on both sides, at another position.")
        for c in pl.changes:
            if c.kind == "resized":
                s.append(f"{_nw(len(c.b))} have another size ({c.note}).")
        out[pl.number] = ex
    return out


# ---------------------------------------------------------------------------------------------
# 12 lay out the report pages: text with fonts for every character, rows, the summary page

CONTENT_H = PAGE_H - 2 * MARGIN - FOOT
LAYOUT_MAX_H = int(0.48 * CONTENT_H)
STYLES = {  # text colour, background, struck out, bold
    "plain": ((30, 30, 30), None, False, False), "ctx": ((105, 105, 105), None, False, False),
    "del": ((170, 25, 25), (252, 214, 214), True, False), "add": ((15, 115, 45), (208, 240, 214), False, False),
    "move": ((35, 75, 195), (214, 224, 251), False, False), "gap": ((140, 140, 140), None, False, False),
    "head": ((20, 20, 20), None, False, True), "label": ((110, 110, 110), None, False, False),
    "missing": ((180, 90, 0), None, False, False), "unknown": ((170, 80, 0), None, False, True),
    "claim": ((25, 25, 25), None, False, False), "claimlab": ((80, 80, 90), None, False, True)}


@functools.lru_cache(maxsize=None)
def _font_files() -> tuple:
    return tuple(f for f in FONTS + FALLBACK_FONTS if Path(f).exists())


@functools.lru_cache(maxsize=None)
def _face(path: str, size: int):
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return None


@functools.lru_cache(maxsize=None)
def _ink(path: str, ch: str) -> bytes:
    im = Image.new("L", (64, 48))
    f = _face(path, 24)
    if f is not None:
        ImageDraw.Draw(im).text((4, 4), ch, font=f, fill=255)
    return im.tobytes()


def _draws(path: str, ch: str) -> bool:
    """True when the font has a glyph for ch: its ink differs from the missing-glyph box, which is
    what the font draws for U+FFFF."""
    return _face(path, 24) is not None and _ink(path, ch) != _ink(path, "￿")


def _runs(s: str, size: int) -> list:
    """[text, font] runs: each character in the first font that draws it."""
    files = _font_files()
    out = []
    for ch in s:
        path = next((p for p in files if ch.isspace() or _draws(p, ch)), files[0] if files else None)
        f = (_face(path, size) if path else None) or ImageFont.load_default()
        if out and out[-1][1] is f:
            out[-1][0] += ch
        else:
            out.append([ch, f])
    return out


def _tw(s: str, size: int) -> float:
    return sum(f.getlength(t) for t, f in _runs(s, size))


def _tdraw(d: ImageDraw.ImageDraw, x: float, y: float, s: str, size: int, fill, bold: bool = False) -> float:
    """Draw s with its top at y; returns the x after it."""
    base = y + round(size * 1.02)
    im = d._image
    im.info.setdefault("report_text", []).append((x, y, size, s, _tw(s, size)))
    for t, f in _runs(s, size):
        d.text((x, base), t, font=f, fill=fill, anchor="ls", stroke_width=1 if bold else 0, stroke_fill=fill)
        x += f.getlength(t)
    return x


def _pieces(w: str, width: int, size: int) -> list:
    if _tw(w, size) <= width:
        return [w]
    out, cur = [], ""
    for ch in w:
        if cur and _tw(cur + ch, size) > width:
            out.append(cur)
            cur = ""
        cur += ch
    return out + ([cur] if cur else [])


def _flow(items: list, width: int, size: int) -> list:
    """Lines of (x, word, style), the words wrapped at width."""
    lines, cur, x, space = [], [], 0.0, _tw(" ", size)
    for w, st in items:
        for piece in _pieces(w, width, size):
            wl = _tw(piece, size)
            if cur and x + wl > width:
                lines.append(cur)
                cur, x = [], 0.0
            cur.append((x, piece, st))
            x += wl + space
    return lines + ([cur] if cur else [])


def _shorten_line(s: str, width: int, size: int) -> str:
    if _tw(s, size) <= width:
        return s
    while s and _tw(s + "…", size) > width:
        s = s[:-1]
    return s + "…"


class Column:
    """A column of text blocks, laid out first and drawn into an image of the height it needs."""

    def __init__(self, width: int):
        self.w, self.ops, self.y = width, [], 0

    def text(self, items: list, size: int = BODY_PT, lead: float = 1.42, after: int = 14, indent: int = 0) -> None:
        lh = round(size * lead)
        for line in _flow(items, self.w - indent, size):
            self.ops.append(("line", self.y, line, size, lh, indent))
            self.y += lh
        self.y += after

    def plain(self, s: str, style: str = "plain", **kw) -> None:
        self.text([(w, style) for w in s.split()], **kw)

    def badge(self, label: str, color) -> None:
        self.ops.append(("badge", self.y, label, color))
        self.y += 62

    def render(self, max_h: int) -> Image.Image:
        h = min(self.y, max_h)
        im = Image.new("RGB", (self.w, max(h, 1)), "white")
        d = ImageDraw.Draw(im)
        cut = False
        for op in self.ops:
            if op[0] == "rect":
                d.rounded_rectangle([0, op[1], self.w - 1, op[2]], radius=10, fill=op[3])
            elif op[0] == "badge":
                _, y, label, color = op
                wl = _tw(label, 28)
                d.rounded_rectangle([0, y, wl + 36, y + 48], radius=10, fill=color)
                _tdraw(d, 18, y + 7, label, 28, (255, 255, 255), bold=True)
            else:
                _, y, line, size, lh, indent = op
                if y + lh > max_h - (lh if self.y > max_h else 0):
                    cut = True
                    continue
                text_start = len(im.info.get("report_text", []))
                for x, w, st in line:
                    fg, bg, strike, bold = STYLES[st]
                    x += indent
                    wl = _tw(w, size)
                    if bg:
                        d.rectangle([x - 3, y + 2, x + wl + 3, y + lh - 3], fill=bg)
                    _tdraw(d, x, y + (lh - size) // 2 - 2, w, size, fg, bold)
                    if strike:
                        ym = y + lh // 2
                        d.line([(x - 2, ym), (x + wl + 2, ym)], fill=fg, width=2)
                # Store the whole visible line, including its spaces, for text readers.
                if line:
                    text_ops = im.info["report_text"]
                    del text_ops[text_start:]
                    last_x, last_word, _ = line[-1]
                    text_ops.append((indent, y + (lh - size) // 2 - 2, size,
                                     " ".join(word for _, word, _ in line),
                                     last_x + _tw(last_word, size)))
        if cut:
            _tdraw(d, 0, h - 40, "… (the image shows the rest)", 24, STYLES["label"][0])
        return im


def _pages_of(res: Result, pl: Place, side: str) -> str:
    doc = res.a if side == "a" else res.b
    return ", ".join(doc.label(p) for p, _ in pl.regions[side]) or "—"


def _claim(ex: Explanation, width: int) -> Image.Image:
    """The agent's claim in a grey box under the evidence, or "Reason unknown". The label is as easy
    to read as the claim, so that a reader cannot take the claim for something the tool found."""
    col = Column(width - 48)
    if ex.unknown:
        col.plain("Reason unknown", "unknown", size=30, after=4)
        col.plain("The agent that ran visdiff did not know why this change was made.", "plain", size=28, after=0)
    else:
        col.plain("Agent's claim", "claimlab", size=28, after=4)
        col.plain(_disp(ex.why), "claim", size=30, after=0)
    inner = col.render(col.y)
    out = Image.new("RGB", (width, inner.height + 40), (244, 244, 246))
    ImageDraw.Draw(out).rectangle([0, 0, 7, out.height], fill=(170, 80, 0) if ex.unknown else (150, 150, 160))
    out.paste(Image.new("RGB", inner.size, (244, 244, 246)), (32, 20))
    mask = inner.convert("L").point(lambda v: 255 if v < 250 else 0)
    out.paste(inner, (32, 20), mask)
    _copy_report_text(out, inner, 32, 20)
    return out


def _copy_report_text(dst: Image.Image, src: Image.Image, x: float, y: float,
                      top: float = 0, bottom: float | None = None) -> None:
    """Carry whole text lines through a paste or vertical crop."""
    for tx, ty, size, value, width in src.info.get("report_text", []):
        if ty >= top and (bottom is None or ty < bottom):
            dst.info.setdefault("report_text", []).append((tx + x, ty - top + y, size, value, width))


def _vstack(*ims: Image.Image, gap: int = 18) -> Image.Image:
    out = Image.new("RGB", (max(i.width for i in ims), sum(i.height for i in ims) + gap * (len(ims) - 1)), "white")
    y = 0
    for i in ims:
        out.paste(i, (0, y))
        _copy_report_text(out, i, 0, y)
        y += i.height + gap
    return out


class Book:
    """Report pages of PAGE_W x PAGE_H px. Blocks are put one under the other across the content
    width, and a block that does not fit starts a new page. The links and bookmarks are collected
    here and written into the PDF."""

    def __init__(self, foot: str):
        self.pages, self.page, self.y, self.foot = [], None, 0, foot
        self.links: list = []       # (page index, (x0, y0, x1, y1) px, target page index)
        self.outline: list = []     # (title, page index)
        self.place_page: dict = {}  # place number -> page index
        self.index_rows: list = []  # (page index, y, place number) of the rows of the index

    def new(self) -> None:
        self.page = Image.new("RGB", (PAGE_W, PAGE_H), "white")
        self.pages.append(self.page)
        self.y = MARGIN

    def room(self) -> int:
        return PAGE_H - MARGIN - FOOT - self.y

    def put(self, im: Image.Image, rule: bool = True) -> tuple:
        """(page index, y) of the block."""
        if self.page is None or im.height > self.room():
            self.new()
        self.page.paste(im, (MARGIN, self.y))
        _copy_report_text(self.page, im, MARGIN, self.y)
        at = (len(self.pages) - 1, self.y)
        self.y += im.height + ROW_GAP // 2
        if rule:
            ImageDraw.Draw(self.page).line([(MARGIN, self.y), (PAGE_W - MARGIN, self.y)], fill=(215, 215, 215), width=2)
        self.y += ROW_GAP // 2
        return at

    def link(self, page: int, x: float, y: float, text: str, size: int, target: int) -> None:
        """A blue text that opens another report page."""
        d = ImageDraw.Draw(self.pages[page])
        x1 = _tdraw(d, x, y, text, size, (35, 85, 200))
        self.links.append((page, (x, y, x1, y + round(size * 1.3)), target))

    def finish(self) -> None:
        n = len(self.pages)
        for i, pg in enumerate(self.pages, 1):
            d = ImageDraw.Draw(pg)
            y = PAGE_H - MARGIN - 20
            _tdraw(d, MARGIN, y, _shorten_line(self.foot, PAGE_W - 2 * MARGIN - 300, 22), 22, (140, 140, 140))
            right = f"page {i} of {n}"
            _tdraw(d, PAGE_W - MARGIN - _tw(right, 22), y, right, 22, (140, 140, 140))


INK = 170   # a pixel darker than this in grey is ink: text, or a mark line. Tints and frames are lighter.


def _ink_rows(im: Image.Image) -> list:
    """The number of ink pixels in each pixel row. A page break at a row without ink cuts no line."""
    ink = im.convert("L").point(lambda v: 1 if v < INK else 0).tobytes()
    w = im.width
    return [ink.count(1, y * w, (y + 1) * w) for y in range(im.height)]


def _breaks(block: Image.Image, first: int, rest: int) -> list:
    """(top, bottom) of each page's part of a block: the first part at most first px high, the
    others at most rest px. Each break is at the row with the least ink in the lower half of a
    part, the lowest of those rows: between two lines of text."""
    ink = _ink_rows(block)
    out, y, limit = [], 0, first
    while block.height - y > limit:
        cut = min(range(y + limit, y + limit // 2, -1), key=lambda r: ink[r - 1])
        out.append((y, cut))
        y, limit = cut, rest
    out.append((y, block.height))
    return out


def _page_end(ink: list, y: int, limit: int) -> int:
    """The end of a part that starts at row y and is at most limit rows high: the lowest row with
    the least ink in the lower half of the part, so that the break falls between two lines."""
    if len(ink) - y <= limit:
        return len(ink)
    return min(range(y + limit, y + limit // 2, -1), key=lambda r: ink[r - 1])


def place_block(book: Book, pl: Place, res: Result, ex: Explanation, img: Image.Image) -> None:
    """One place: what the tool found as the heading, the marked crops, the tool's own lines, and
    the agent's claim last. A place taller than a page goes on onto the next pages. It never makes
    the words smaller. Before and after side by side break each at a gap between two of their own
    lines, because their lines are not always at the same height. Each next page repeats the
    heading, the before and after labels and the link back to the summary."""
    head = Column(CONTENT_W)
    head.text([(ex.heading, "head")], size=40, after=2)
    sub = f"Place {pl.number}  ·  before {_pages_of(res, pl, 'a')}  →  after {_pages_of(res, pl, 'b')}"
    head.plain(sub, "label", size=26, after=12)
    hi = head.render(CONTENT_H)
    found = Column(CONTENT_W)
    for s in ex.sentences:
        if ex.heading.strip("“”") not in s:        # a sentence that only repeats the heading is left out
            found.plain(s, "ctx", size=26, after=4)
    k = min(1.0, CONTENT_W / img.width)
    crops = _fit(img, k)
    tail = ([found.render(CONTENT_H)] if found.y else []) + [_claim(ex, CONTENT_W)]
    back = "Back to the summary"
    pages = []

    def put(im: Image.Image, rule: bool, link_y: int) -> None:
        page, top = book.put(im, rule)
        if link_y and page not in pages:
            pages.append(page)
            book.link(page, PAGE_W - MARGIN - _tw(back, 26), top + link_y, back, 26, 0)

    whole = _vstack(hi, crops, *tail)
    if whole.height <= CONTENT_H:
        put(whole, True, round(40 * 1.42) + 4)
    else:
        labels = [(round(x * k), round(top * k), round(bottom * k), name)
                  for x, top, bottom, name in getattr(img, "labels", [])]
        beside = len(labels) == 2 and labels[0][1] == labels[1][1]
        xs = [0, labels[1][0], crops.width] if beside else [0, crops.width]
        columns = list(zip(xs, xs[1:]))
        inks = [_ink_rows(crops.crop((x0, 0, x1, crops.height))) for x0, x1 in columns]
        more = Column(CONTENT_W)
        more.text([(ex.heading, "head")], size=32, after=2)
        more.plain(f"Place {pl.number}, continued", "label", size=26, after=8)
        more_head = more.render(CONTENT_H)
        label_h = 46
        ys = [0] * len(columns)
        first = True
        while any(y < crops.height for y in ys):
            limit = CONTENT_H - (hi.height + 18 if first else more_head.height + label_h)
            ends = [_page_end(ink, y, limit) for ink, y in zip(inks, ys)]
            part = Image.new("RGB", (crops.width, max(e - y for e, y in zip(ends, ys))), "white")
            for (x0, x1), y, e in zip(columns, ys, ends):
                part.paste(crops.crop((x0, y, x1, e)), (x0, 0))
                for tx, ty, size, value, width in crops.info.get("report_text", []):
                    if x0 <= tx < x1 and y <= ty < e:
                        part.info.setdefault("report_text", []).append((tx, ty - y, size, value, width))
            if first:
                part = _vstack(hi, part)
            else:
                repeat = [(x, name) for x, top, bottom, name in labels
                          if any(x0 <= x < x1 and top - label_h < y < bottom for (x0, x1), y in zip(columns, ys))]
                strip = Image.new("RGB", (crops.width, label_h if repeat else 0), "white")
                for x, name in repeat:
                    _tdraw(ImageDraw.Draw(strip), x, 6, f"{name}, continued", 26, NEUTRAL, bold=True)
                part = _vstack(more_head, strip, part, gap=0)
            put(part, False, round((40 if first else 32) * 1.42) + 4)
            ys, first = ends, False
        rest = _vstack(*tail)
        if rest.height <= book.room():
            put(rest, True, 0)
        else:
            tail_limit = CONTENT_H - more_head.height - 18
            for y0, y1 in _breaks(rest, tail_limit, tail_limit):
                fragment = rest.crop((0, y0, rest.width, y1))
                fragment.info.pop("report_text", None)
                _copy_report_text(fragment, rest, 0, 0, y0, y1)
                put(_vstack(more_head, fragment), y1 >= rest.height, round(32 * 1.42) + 4)
    book.place_page[pl.number] = pages[0]
    book.outline.append((f"Place {pl.number}: {ex.heading}", pages[0]))


def _middle(s: str, width: int, size: int) -> str:
    if _tw(s, size) <= width:
        return s
    k = len(s) // 2
    while k > 4 and _tw(s[:k // 2] + " … " + s[-(k // 2):], size) > width:
        k -= 2
    return s[:k // 2] + " … " + s[-(k // 2):]


INDEX_COLS = (150, 1250, 760)                      # place, detected change, printed pages; the report page takes the rest


def cover(book: Book, res: Result, exps: dict, source: str) -> int:
    """The first page: the two files, the counts, how to read, where the reasons come from, the
    marks, and the index. Returns the free height under the index on the first page."""
    A, B = res.a, res.b
    W = CONTENT_W
    book.new()
    d = ImageDraw.Draw(book.page)
    y = MARGIN
    _tdraw(d, MARGIN, y, "Document changes", 58, (20, 20, 20), bold=True)
    y += 92
    bw = (W - 40) // 2
    disclosures = []
    for doc in (A, B):
        disclosure = Column(bw - 52)
        if getattr(doc, "conversion", ""):
            disclosure.plain(f"{doc.conversion} Rendered PDF SHA-256 {doc.pdf_sha}", size=22, after=0)
        disclosures.append(disclosure)
    box_height = 150 + max((c.y for c in disclosures), default=0)
    for k, (doc, name) in enumerate(((A, "Before"), (B, "After"))):
        x = MARGIN + k * (bw + 40)
        d.rounded_rectangle([x, y, x + bw, y + box_height], radius=14, outline=(190, 190, 190), width=3)
        _tdraw(d, x + 26, y + 16, name, 30, NEUTRAL, bold=True)
        _tdraw(d, x + 160, y + 18, _middle(ascii_if_no_font(doc.name), bw - 190, 28), 28, (30, 30, 30))
        _tdraw(d, x + 26, y + 84, f"{doc.npages} page{'s' if doc.npages != 1 else ''}  ·  {doc.time}  ·  "
                                  f"SHA-256 {doc.sha[:12]}", 24, (105, 105, 105))
        if disclosures[k].y:
            detail = disclosures[k].render(disclosures[k].y)
            book.page.paste(detail, (x + 26, y + 120))
            _copy_report_text(book.page, detail, x + 26, y + 120)
    y += box_height + 30
    cnt = Counter(e.verdict for e in exps.values())
    col = Column(W)
    if res.places:
        parts = [f"{cnt[k]} {COUNT_PHRASE[k]}" for k in VERDICT if cnt[k]]
        col.plain(f"{len(res.places)} place{'s' if len(res.places) != 1 else ''}  ·  " + "  ·  ".join(parts), "head", size=40, after=8)
    else:
        col.plain("No change in the words or the embedded images.", "head", size=40, after=8)
    if A.npages != B.npages:
        col.plain(f"The page count changed: {A.npages} → {B.npages}.", "plain", size=30, after=8)
    rendered = col.render(CONTENT_H)
    book.page.paste(rendered, (MARGIN, y))
    _copy_report_text(book.page, rendered, MARGIN, y)
    y += col.y + 6
    unknown = sum(e.unknown for e in exps.values())
    given = len(exps) - unknown
    hint = Column(W - 60)
    hint.plain("Read the marked page first. Then check the agent's claim under it.", "plain", size=30, after=6)
    hint.plain(f"The claims come from {source}: {given} given, {unknown} unknown. visdiff found the changes; "
               "it cannot check the claims.", "plain", size=26, after=0)
    hi = hint.render(CONTENT_H)
    d.rounded_rectangle([MARGIN, y, MARGIN + W, y + hi.height + 36], radius=12, fill=(244, 244, 246))
    book.page.paste(hi, (MARGIN + 30, y + 18), hi.convert("L").point(lambda v: 255 if v < 250 else 0))
    _copy_report_text(book.page, hi, MARGIN + 30, y + 18)
    y += hi.height + 60
    x = MARGIN
    lw = 3
    for label, kind in (("removed", "del"), ("added", "add"), ("moved", "move"), ("changed image area", "image"),
                        ("place number and border", "place")):
        c = COLOR.get(kind, NEUTRAL)
        if kind == "del":
            d.rectangle([x, y + 8, x + 60, y + 36], fill=tuple(int(v * 0.25 + 255 * 0.75) for v in c))
            d.line([(x, y + 22), (x + 60, y + 22)], fill=c, width=2 * lw)
        elif kind == "add":
            d.rectangle([x, y + 8, x + 60, y + 36], fill=tuple(int(v * 0.25 + 255 * 0.75) for v in c))
            d.line([(x, y + 40), (x + 60, y + 40)], fill=c, width=2 * lw)
        elif kind == "move":
            d.rectangle([x, y + 8, x + 60, y + 36], fill=tuple(int(v * 0.18 + 255 * 0.82) for v in c), outline=c, width=lw)
        elif kind == "image":
            d.rectangle([x, y + 6, x + 60, y + 38], outline=c, width=3 * lw)
        else:
            d.rectangle([x, y + 6, x + 60, y + 38], outline=c, width=lw + 1)
            d.rectangle([x, y + 6, x + 22, y + 22], fill=c)
        x = _tdraw(d, x + 74, y + 4, label, 28, (40, 40, 40)) + 56
    y += 70
    foot = [res.versions,
            f"Not marked: {res.counts['spacing-only runs']} spacing-only runs, {res.counts['page numbers']} page numbers, "
            f"{res.counts['running heads']} running-head rows, {res.counts['leader dots']} leader dots (both documents). "
            "Not compared: the lines of drawings that have no words."]
    foot_h = 2 * 40 + 20
    xs = [MARGIN, MARGIN + INDEX_COLS[0], MARGIN + sum(INDEX_COLS[:2]), MARGIN + sum(INDEX_COLS)]

    def header(y):
        for label, x in zip(("Place", "What the tool found", "Printed page, before → after", "Report page"), xs):
            _tdraw(d, x, y, label, 26, (110, 110, 110), bold=True)
        d.line([(MARGIN, y + 44), (PAGE_W - MARGIN, y + 44)], fill=(190, 190, 190), width=2)
        return y + 54
    if res.places:
        y = header(y)
    for pl in res.places:
        ex = exps[pl.number]
        limit = PAGE_H - MARGIN - FOOT - (foot_h if len(book.pages) == 1 else 0)
        if y + 46 > limit:
            book.new()
            d = ImageDraw.Draw(book.page)
            _tdraw(d, MARGIN, MARGIN, "Index, continued", 34, (20, 20, 20), bold=True)
            y = header(MARGIN + 64)
        _tdraw(d, xs[0], y, str(pl.number), 28, (20, 20, 20), bold=True)
        _tdraw(d, xs[1], y, _shorten_line(ex.heading, INDEX_COLS[1] - 30, 28), 28, (30, 30, 30))
        _tdraw(d, xs[2], y, _shorten_line(f"{_pages_of(res, pl, 'a')} → {_pages_of(res, pl, 'b')}", INDEX_COLS[2] - 30, 26),
               26, (70, 70, 70))
        book.index_rows.append((len(book.pages) - 1, y, pl.number))
        y += 46
    fd = ImageDraw.Draw(book.pages[0])
    fy = PAGE_H - MARGIN - FOOT - foot_h + 20
    for line in foot:
        _tdraw(fd, MARGIN, fy, _shorten_line(line, W, 22), 22, (130, 130, 130))
        fy += 40
    free = (PAGE_H - MARGIN - FOOT - foot_h - y - 30) if len(book.pages) == 1 else 0
    book.y = y + 20
    return free


def where_to_look(book: Book, res: Result, pair: tuple, im: Image.Image, max_h: int, links: bool) -> None:
    """One page overview with its title, at the current place of the book, and links to the places
    that it shows."""
    pa, pb = pair
    title = (f"Where to look  ·  before {res.a.label(pa) if pa is not None else '—'}  ·  "
             f"after {res.b.label(pb) if pb is not None else '—'}")
    d = ImageDraw.Draw(book.page)
    _tdraw(d, MARGIN, book.y, title, 34, (20, 20, 20), bold=True)
    y = book.y + 60
    s = min(1.0, CONTENT_W / im.width, (max_h - 130) / im.height)
    small = _fit(im, s)
    book.page.paste(small, (MARGIN + (CONTENT_W - small.width) // 2, y))
    y += small.height + 14
    if links:
        shown = [pl.number for pl in res.places if any(p == pa for p, _ in pl.regions["a"]) or
                 any(p == pb for p, _ in pl.regions["b"])]
        x = MARGIN
        page = len(book.pages) - 1
        for n in shown:
            if n in book.place_page:
                x = _tdraw(d, x, y, f"Place {n}: ", 26, (70, 70, 70))
                label = f"report page {book.place_page[n] + 1}"
                book.link(page, x, y, label, 26, book.place_page[n])
                x += _tw(label, 26) + 40
    book.y = y + 50


# ---------------------------------------------------------------------------------------------
# 13 write the PDF

def quantize(im: Image.Image) -> Image.Image:
    """The page in 256 colours or fewer. Median cut keeps them all where they are needed: the fast
    octree method used 18 colours for a page of 234 and was off by 3 grey levels on average on a
    place image, median cut by 0.07 (2026-11-25)."""
    return im.convert("RGB").quantize(256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)


def _png_parts(im: Image.Image) -> tuple:
    """(width, height, bits, palette, zlib data) of the page as a PNG of 256 colours or fewer: the
    PDF takes PNG's compressed rows as they are, with the PNG predictors. 256 colours keep the
    anti-aliased text and the marks, and make the file about a third of the size of full colour."""
    buf = io.BytesIO()
    quantize(im).save(buf, "PNG", compress_level=6)
    data, pos, idat, ihdr, plte = buf.getvalue(), 8, [], None, b""
    while pos < len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        if kind == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            plte = body
        elif kind == b"IDAT":
            idat.append(body)
        pos += 12 + n
    w, h, depth, ctype, _, _, interlace = ihdr
    if ctype != 3 or interlace or not plte:
        raise Fail(f"unexpected PNG from Pillow: colour type {ctype}, interlace {interlace}")
    return w, h, depth, plte, b"".join(idat)


def _pdf_text(s: str) -> bytes:
    return b"<FEFF" + s.encode("utf-16-be").hex().upper().encode() + b">"


def write_pdf(pages: list, path: Path, title: str, links: list = (), outline: list = ()) -> None:
    """Each page image as one page of a PDF at PAGE_DPI. The rows are compressed without loss, so
    the text in the images stays sharp (JPEG, Pillow's own PDF writer, blurs it). links are
    (page, (x0, y0, x1, y1) in px, target page): areas that open another page. outline is
    (title, page): the bookmarks of the viewer."""
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as ex:
        parts = list(ex.map(_png_parts, pages))
    objs, kids = [b"", b""], []
    chars = sorted({ch for page in pages for _, _, _, value, _ in page.info.get("report_text", [])
                    for ch in value})
    if len(chars) > 65534:
        raise Fail("too many distinct characters in report text")
    codes = {ch: i + 1 for i, ch in enumerate(chars)}
    widths = {ch: max(1, round(_tw(ch, 100) * 10)) for ch in chars}
    font_obj = 3 + 3 * len(pages)

    def page_obj(k):                               # each page is 3 objects: image, content, page
        return 5 + 3 * k
    annots: dict = {}
    for page, (x0, y0, x1, y1), target in links:
        h = parts[page][1] * 72 / PAGE_DPI
        k = 72 / PAGE_DPI
        annots.setdefault(page, []).append(
            b"<< /Type /Annot /Subtype /Link /Rect [%.2f %.2f %.2f %.2f] /Border [0 0 0] /Dest [%d 0 R /Fit] >>"
            % (x0 * k, h - y1 * k, x1 * k, h - y0 * k, page_obj(target)))
    for k, (w, h, bits, plte, data) in enumerate(parts):
        pw, ph = w * 72 / PAGE_DPI, h * 72 / PAGE_DPI
        space = b"[/Indexed /DeviceRGB %d <%s>]" % (len(plte) // 3 - 1, plte.hex().upper().encode())
        objs.append(b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace %s "
                    b"/BitsPerComponent %d /Filter /FlateDecode /DecodeParms << /Predictor 15 /Colors 1 "
                    b"/BitsPerComponent %d /Columns %d >> /Length %d >>\nstream\n" % (w, h, space, bits, bits, w, len(data))
                    + data + b"\nendstream")
        content = bytearray(b"q %.2f 0 0 %.2f 0 0 cm /Im0 Do Q\n" % (pw, ph))
        for x, y, size, value, width in sorted(pages[k].info.get("report_text", []), key=lambda t: (t[1], t[0])):
            if not value:
                continue
            fontsize = size * 72 / PAGE_DPI
            encoded = b"".join(codes[ch].to_bytes(2, "big") for ch in value).hex().upper().encode()
            measured = sum(widths[ch] for ch in value) * size / 1000
            scale = 100 * width / measured if measured else 100
            content += (b"BT /Ftext %.4f Tf 3 Tr %.4f Tz 1 0 0 1 %.4f %.4f Tm <%s> Tj ET\n"
                        % (fontsize, scale, x * 72 / PAGE_DPI,
                           ph - (y + round(size * 1.02)) * 72 / PAGE_DPI, encoded))
        content = bytes(content)
        objs.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
        an = b" /Annots [" + b" ".join(annots[k]) + b"]" if k in annots else b""
        objs.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %.2f %.2f] /Resources << /XObject << /Im0 %d 0 R >> /Font << /Ftext %d 0 R >> >> "
                    b"/Contents %d 0 R%s >>" % (pw, ph, len(objs) - 1, font_obj, len(objs), an))
        kids.append(len(objs))
        assert kids[-1] == page_obj(k)
    # A Unicode map gives the invisible text the exact characters, independent of installed fonts.
    cmap = [b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap",
            b"/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
            b"/CMapName /ReportText def /CMapType 2 def",
            b"1 begincodespacerange <0000> <FFFF> endcodespacerange"]
    mappings = [(codes[ch], ch.encode("utf-16-be").hex().upper().encode()) for ch in chars]
    for start in range(0, len(mappings), 100):
        chunk = mappings[start:start + 100]
        cmap.append(b"%d beginbfchar" % len(chunk))
        cmap.extend(b"<%04X> <%s>" % pair for pair in chunk)
        cmap.append(b"endbfchar")
    cmap.append(b"endcmap CMapName currentdict /CMap defineresource pop end end")
    cmap_data = b"\n".join(cmap)
    objs.append(b"<< /Type /Font /Subtype /Type0 /BaseFont /ReportText /Encoding /Identity-H "
                b"/DescendantFonts [%d 0 R] /ToUnicode %d 0 R >>" % (font_obj + 1, font_obj + 2))
    objs.append(b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /ReportText "
                b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
                b"/DW 500 /W [1 [%s]] /CIDToGIDMap /Identity /FontDescriptor %d 0 R >>"
                % (b" ".join(str(widths[ch]).encode() for ch in chars), font_obj + 3))
    objs.append(b"<< /Length %d >>\nstream\n" % len(cmap_data) + cmap_data + b"\nendstream")
    objs.append(b"<< /Type /FontDescriptor /FontName /ReportText /Flags 32 "
                b"/FontBBox [0 -250 1000 1000] /ItalicAngle 0 /Ascent 800 /Descent -200 "
                b"/CapHeight 700 /StemV 80 >>")
    catalog = b"<< /Type /Catalog /Pages 2 0 R"
    if outline:
        root = len(objs) + 1
        n = len(outline)
        objs.append(b"<< /Type /Outlines /First %d 0 R /Last %d 0 R /Count %d >>" % (root + 1, root + n, n))
        for i, (name, page) in enumerate(outline):
            me = root + 1 + i
            prev = b" /Prev %d 0 R" % (me - 1) if i else b""
            nxt = b" /Next %d 0 R" % (me + 1) if i < n - 1 else b""
            objs.append(b"<< /Title " + _pdf_text(name) + b" /Parent %d 0 R%s%s /Dest [%d 0 R /Fit] >>"
                        % (root, prev, nxt, page_obj(page)))
        catalog += b" /Outlines %d 0 R /PageMode /UseOutlines" % root
    objs[0] = catalog + b" >>"
    objs[1] = b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % k for k in kids) + b"] /Count %d >>" % len(kids)
    objs.append(b"<< /Title " + _pdf_text(title) + b" /Producer (visdiff " + VERSION.encode() + b") >>")
    out, offsets = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"), []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % off for off in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R /Info %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, len(objs), xref)
    fd, tmpname = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".part", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(out)
        os.replace(tmpname, path)
    finally:
        if os.path.exists(tmpname):
            os.unlink(tmpname)


def write(res: Result, out: Path, tmp: Path, whys: dict | None = None, source: str = "the --explain file",
          moved: dict | None = None, exps: dict | None = None) -> Path | None:
    """The report PDF: the summary page with the index and the first page overview, then each
    place in page order, then the other page overviews. No file for identical inputs."""
    path = out if out.suffix.lower() == ".pdf" else out / "visdiff.pdf"
    if res.identical:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    moved = moved_parts(res) if moved is None else moved
    exps = explain(res, whys, moved) if exps is None else exps
    res.unexplained = [n for n, e in exps.items() if not e.why]
    book = Book(f"visdiff  ·  {Path(res.a.name).name}  →  {Path(res.b.name).name}")
    free = cover(book, res, exps, source)
    if res.places:
        need_pages = {"a": {p for pl in res.places for p, _ in pl.regions["a"]},
                      "b": {p for pl in res.places for p, _ in pl.regions["b"]}}
        pages = {"a": Pages(res.a, need_pages["a"], tmp, "a"), "b": Pages(res.b, need_pages["b"], tmp, "b")}
        mk = {"a": marks(res, "a", moved), "b": marks(res, "b", moved)}
        pairs = overview_pairs(res)
        # Pillow and zlib release the interpreter lock, so the images are made in threads
        with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as ex:
            placed = list(ex.map(lambda pl: place_image(pl, res, pages, mk), res.places))
            views = list(ex.map(lambda pair: overview(res, pages, mk, *pair), pairs))
        on_cover = free >= 700                     # the first overview fits under the index
        if on_cover:
            where_to_look(book, res, pairs[0], views[0], free, links=False)
        book.y = PAGE_H                            # the places start on a new page
        for pl, im in zip(res.places, placed):
            place_block(book, pl, res, exps[pl.number], im)
        for k, (pair, im) in enumerate(zip(pairs, views)):
            if k == 0 and on_cover:
                continue
            book.new()
            where_to_look(book, res, pair, im, CONTENT_H, links=True)
            book.outline.append((f"Where to look: before {res.a.label(pair[0]) if pair[0] is not None else '—'}",
                                 len(book.pages) - 1))
        x = MARGIN + sum(INDEX_COLS)
        for page, y, n in book.index_rows:
            book.link(page, x, y, f"page {book.place_page[n] + 1}", 28, book.place_page[n])
    book.finish()
    write_pdf(book.pages, path, f"visdiff: {Path(res.a.name).name} → {Path(res.b.name).name}", book.links, book.outline)
    return path


def _opener() -> str | None:
    """The program that opens a file in its default viewer."""
    return find("open") if sys.platform == "darwin" else find("xdg-open")


# ---------------------------------------------------------------------------------------------

def read_explanations(path: Path) -> dict:
    """Place number -> why, from a file of lines 'PLACE: text'. PLACE is a number, a range 4-9, or
    a list of both, 3,5,7-9. Empty lines and lines that start with # are skipped. A malformed line
    or a place given twice is an error, so that no explanation is lost without notice."""
    out = {}
    for k, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.fullmatch(r"([\d,\s-]+):\s*(.+)", s)
        if not m:
            raise Fail(f"{path}:{k}: a line must be 'PLACE: text', for example '12: …' or '4-9: …'")
        places = set()
        for part in m.group(1).split(","):
            r = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+)\s*)?", part)
            if not r or (r.group(2) and int(r.group(2)) < int(r.group(1))):
                raise Fail(f"{path}:{k}: {part.strip()!r} is not a place number or a range")
            places.update(range(int(r.group(1)), int(r.group(2) or r.group(1)) + 1))
        for p in sorted(places):
            if p in out:
                raise Fail(f"{path}:{k}: place {p} is explained twice")
            out[p] = m.group(2).strip()
    return out


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(prog="visdiff", description="Compare documents and explain what changed on the page, in one PDF.")
    ap.add_argument("before", nargs="?", help="PDF, Word, slide, or PostScript file; also REV:PATH at a git revision")
    ap.add_argument("after", nargs="?")
    ap.add_argument("-o", "--out", type=Path,
                    help="the PDF to write; a path that does not end in .pdf is a folder, and the file in it is "
                         "visdiff.pdf (default: a new file under the temporary folder)")
    ap.add_argument("--open", action="store_true", help="open the PDF in the default viewer")
    ap.add_argument("--explain", type=Path, metavar="FILE",
                    help="required when the PDFs differ: one line per place, 'PLACE: reason', or 'PLACE: unknown' "
                         "when the reason is not known. PLACE is a number, a range 4-9 or a list 3,5,7-9. Every "
                         "place needs a line. Place numbers are those of a first run without --explain, which "
                         "prints them and writes no report")
    ap.add_argument("--note", nargs=2, action="append", default=[], metavar=("PLACE", "TEXT"),
                    help="the line of one place: the same as one line of --explain")
    ap.add_argument("--box", nargs=3, action="append", default=[], metavar=("LABEL", "BPAGE:x0,y0,x1,y1", "APAGE:x0,y0,x1,y1"),
                    help="box a known change by hand, in points from the top left; pages count from 1")
    ap.add_argument("--version", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.version:
            print(versions())
            return 0
        if not args.after:
            ap.error("BEFORE and AFTER are required")
        if args.out:
            report_path = args.out if args.out.suffix.lower() == ".pdf" else args.out / "visdiff.pdf"
            for source in [Path(args.before), Path(args.after), args.explain]:
                if source is None or not source.exists():
                    continue
                same = report_path.resolve() == source.resolve()
                if report_path.exists():
                    same = same or report_path.samefile(source)
                if same:
                    raise Fail(f"the report would overwrite {source}. Choose a different output path.")
        whys = read_explanations(args.explain) if args.explain else {}
        for n, s in args.note:
            if not n.isdigit():
                raise Fail(f"--note {n}: the place must be a number")
            if int(n) in whys:
                raise Fail(f"--note {n}: place {n} is explained twice")
            whys[int(n)] = s
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            res = compare(args.before, args.after, tmp, args.box)
            out = args.out or Path(tempfile.gettempdir()) / "visdiff" / ((
                time.strftime("%Y%m%d-%H%M%S") + f"-{Path(args.before).stem[:30]}-vs-{Path(args.after).stem[:30]}-"
                f"{uuid.uuid4().hex[:12]}.pdf").replace(":", "_"))
            moved = moved_parts(res) if res.places else {}
            exps = explain(res, whys, moved)
            sys.stdout.write(report(res, exps))    # first, so that the agent has the places before the report is made
            sys.stdout.flush()
            unknown = sorted(set(whys) - {pl.number for pl in res.places})
            if unknown:
                raise Fail(f"no report written: no place {', '.join(map(str, unknown))}. "
                           "Check the explanation file against these inputs.")
            # Every place needs a line: a reason, or "unknown" when the agent that runs the tool does not
            # know why the change was made. So no place can go into the report without notice.
            gaps = [pl.number for pl in res.places if not exps[pl.number].why]
            if res.places and (gaps or not (args.explain or args.note)):
                listed = ", ".join(map(str, gaps))
                if not (args.explain or args.note):
                    raise Fail(f"no report written: --explain FILE is required. Write one line 'PLACE: reason' for each "
                               f"place ({listed}), or 'PLACE: unknown' when the reason is not known, and run again "
                               "with --explain FILE.")
                raise Fail(f"no report written: no line for place{'s' if len(gaps) != 1 else ''} {listed}. "
                           "Add 'PLACE: reason', or 'PLACE: unknown', for each to the --explain file.")
            if args.explain:
                saved = time.strftime("%Y-%m-%d %H:%M", time.localtime(args.explain.stat().st_mtime))
                source = f"{args.explain.name} (saved {saved})"
            else:
                source = "--note"
            if res.places:
                print("visdiff: writing the report", file=sys.stderr, flush=True)
            path = write(res, out, tmp, whys, source, moved, exps)
        if path:
            n_unknown = sum(e.unknown for e in exps.values())
            print(f"report: {path}")
            print(f"reasons: {len(exps) - n_unknown} given, {n_unknown} unknown")
        if args.open and path:
            opener = _opener()
            if opener:
                subprocess.run([opener, str(path)])
            else:
                print("visdiff: warning: no program to open the PDF (open or xdg-open); nothing opened", file=sys.stderr)
        return 1 if res.changes else 0
    except (Fail, OSError, UnicodeError) as e:
        print(f"visdiff: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
