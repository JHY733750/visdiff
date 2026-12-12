#!/usr/bin/env python3
"""visdiff: compare two built PDFs and show what changed on the printed page.

usage: visdiff BEFORE AFTER --explain FILE [-o FILE.pdf] [--open] [--note PLACE TEXT] [--box LABEL BPAGE:x0,y0,x1,y1 APAGE:x0,y0,x1,y1]

Each side is a file path or REV:PATH, a file at a git revision. The words of both documents and
their boxes are put in reading order over all pages and aligned as one sequence, so text that only
moves to the next column or page is no change. Running heads are left out. Each difference gets a
kind: removed, added, replaced, moved, resized, or image (an embedded image whose content changed).
The output is one PDF: a summary page, then each place with the before and after page side by side
and beside it why the change was made, from --explain, then the page overviews. The list of changes
is also printed. --explain is required when a place has changed words or figures, because only the
author of a change can say why: a first run without it prints the numbered places and writes no
report; the second run with --explain FILE writes it. Exit status: 0 no change, 1 changes (report
written), 2 error, including a missing --explain or a changed place without a line in it.

The reasons for each rule are in README.md, in the section "How it works".
"""
from __future__ import annotations

import argparse
import difflib
import functools
import hashlib
import html
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import io
import struct
import zlib

from PIL import Image, ImageChops, ImageDraw, ImageFont

VERSION = "0.2"

# Lengths are fractions of the median word height on the page, so that one rule fits a large-format
# page (words 33 pt high) and an A4 page of body text (11 pt).
LINE_TOL = 0.5        # boxes whose tops differ by less than this are on one row (a subscript too)
GAP_COLUMN = 1.0      # a column gap is at least this wide...
GUTTER = 0.2          # ...and the lines cover less than this fraction of the usual height there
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
WORD_PX = 26          # word height in pixels at which pages are rendered
MIN_WORD_PX = 14      # below this, before and after are put one above the other
GAP_PX = 24
FURNITURE_PAGES = 3   # a row in the top or bottom band whose words (without digits) are on this many pages is a running head
MIN_RELOCATE = 15     # characters (without spaces) and MIN_MOVED_WORDS words: a shorter run shared by a removed
GAP_FILL = 3          # words between two moved parts of one run that moved with them
BAG_MIN, BAG_SHARE = 10, 0.7   # a moved table read in another order: shared words, and their share of the smaller run
MIN_MOVED_WORDS = 5   # and an added run is an edit, not a move by the text flow ("Fig. 4", "[9]" are in many runs)

# the report: one PDF of page images, PAGE_DPI pixels per inch
PAGE_W, PAGE_H, PAGE_DPI = 2800, 1980, 200
MARGIN, FOOT, ROW_GAP = 70, 56, 36
TEXT_W = 820                                   # the explanation column
IMG_W = PAGE_W - 2 * MARGIN - 50 - TEXT_W      # the image column
BODY_PT = 27
NUMBER = re.compile(r"^[-+−]?\d+([.,]\d+)*%?$")
LEADER = re.compile(r"^[.·․…⋅]+$")
PAGE_NUMBER = re.compile(r"^[-–—]?(\d+|[ivxlcdm]+)[-–—]?$", re.IGNORECASE)   # "11", "- 11 -", "vi"
COLOR = {"del": (215, 45, 45), "add": (25, 150, 60), "move": (40, 90, 220), "resize": (40, 90, 220),
         "image": (230, 125, 0), "box": (40, 90, 220)}
PLACE_BOX = (190, 30, 30)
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
    unexplained: list = field(default_factory=list)  # places with changed words or figures and no --explain text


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


def check(name: str, path: Path, t: str | None) -> Doc:
    r = subprocess.run([need("pdfinfo"), str(path)], capture_output=True, text=True, errors="replace")
    m = re.search(r"^Pages:\s+(\d+)", r.stdout, re.M)
    if r.returncode or not m:
        raise Fail(f"{name}: not a complete PDF ({(r.stderr.strip().splitlines() or ['pdfinfo failed'])[-1]})")
    data = path.read_bytes()
    # pdfinfo repairs a file that a build is still writing; a complete PDF ends with %%EOF
    if b"%%EOF" not in data[-1024:]:
        raise Fail(f"{name}: not a complete PDF (no %%EOF at the end; is a build still writing it?)")
    when = t or time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(path.stat().st_mtime))
    return Doc(name, path, hashlib.sha256(data).hexdigest(), when, int(m.group(1)))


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


def _gutters(lines: list, h: float) -> list:
    """The column gaps of a page: x intervals at least GAP_COLUMN wide where the lines of the
    whole page cover little height (less than GUTTER of the usual cover). A local test is not
    enough: on a large page the right part of a header and the section headings of both columns
    leave gaps that are not columns, and they move when the text moves."""
    x_lo = int(min(ln[0][0] for ln in lines))
    n = int(max(ln[0][2] for ln in lines)) + 1 - x_lo
    step = [0.0] * (n + 1)
    for box, _ in lines:
        step[int(box[0]) - x_lo] += box[3] - box[1]
        step[int(box[2]) - x_lo] -= box[3] - box[1]
    cover, c = [], 0.0
    for s in step[:n]:
        c += s
        cover.append(c)
    usual = sorted(cover)[int(0.9 * (n - 1))]
    out, start = [], None
    for x, c in enumerate(cover):
        if c <= GUTTER * usual:
            start = x if start is None else start
        else:
            if start is not None and x - start >= GAP_COLUMN * h:
                out.append((start + x_lo, x + x_lo))
            start = None
    return out


def _cut(line: tuple, gutters: list) -> list:
    """A line in pieces, cut where the space between two neighbouring words spans a whole column gap.
    pdftotext joins the lines of two columns into one line when their baselines agree. A title has
    no space that wide, so it stays one line and still crosses the gap."""
    words = sorted(line[1], key=lambda w: w[0][0])
    pieces, cur = [], [words[0]]
    for w in words[1:]:
        if any(cur[-1][0][2] < g0 + 1 and w[0][0] > g1 - 1 for g0, g1 in gutters):   # gaps are in whole points
            pieces.append(cur)
            cur = []
        cur.append(w)
    pieces.append(cur)
    if len(pieces) == 1:
        return [line]
    return [((min(b[0] for b, _ in ws), min(b[1] for b, _ in ws), max(b[2] for b, _ in ws), max(b[3] for b, _ in ws)), ws)
            for ws in pieces]


def _order(lines: list, h: float) -> list:
    """Groups of lines in reading order. A line across a column gap (a title, a full-width
    figure caption) closes a segment; inside a segment the columns are read left to right."""
    # the gaps come from the word boxes: a word never crosses a column gap, but a joined line does
    gutters = _gutters([(box, None) for _, words in lines for box, _ in words], h)
    lines = [piece for ln in lines for piece in _cut(ln, gutters)]
    mids = [(a + b) / 2 for a, b in gutters]
    segments, cur = [], []
    for ln in sorted(lines, key=lambda ln: (ln[0][1], ln[0][0])):
        if any(ln[0][0] < m < ln[0][2] for m in mids):
            if cur:
                segments.append(cur)
            segments.append([ln])
            cur = []
        else:
            cur.append(ln)
    if cur:
        segments.append(cur)
    groups = []
    for seg in segments:
        for k in range(len(mids) + 1):
            col = [ln for ln in seg if sum(1 for m in mids if (ln[0][0] + ln[0][2]) / 2 > m) == k]
            if col:
                groups.append(col)
    return groups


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
        for leaf in _order(lines, h):
            leaf_rows = []
            for box, words in sorted(leaf, key=lambda ln: (ln[0][1], ln[0][0])):
                r = leaf_rows[-1] if leaf_rows else None
                if r and (abs(box[1] - r[0][1]) < LINE_TOL * h or r[0][1] <= (box[1] + box[3]) / 2 <= r[0][3]):
                    r[0] = (min(r[0][0], box[0]), min(r[0][1], box[1]), max(r[0][2], box[2]), max(r[0][3], box[3]))
                    r[1].extend(words)
                else:
                    leaf_rows.append([box, list(words)])
            rows += leaf_rows
        W, H = doc.sizes[p]
        for box, words in rows:
            m = PAGE_NUMBER.match("".join(t for _, t in words)) if len(words) <= 3 else None
            if m and (box[1] > H * (1 - PAGE_BAND) or box[3] < H * PAGE_BAND):
                doc.labels[p] = m.group(1)
                counts["page numbers"] += 1
                continue
            # a number keeps its place only in a row of several numbers (a table row): there it
            # tells which of three equal cells went; in running text it would make reflow a change
            table = sum(1 for _, t in words if NUMBER.match(t)) >= 2
            doc.rows.append((p, box))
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
    out = tmp / f"img_{doc.sha[:12]}"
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
                regions.append((p, (max(0, x0 - m / 2), max(0, y0 - m), min(W, x1 + m / 2), min(H, y1 + m))))
            pl.regions[side] = regions
        ra, rb = pl.regions["a"], pl.regions["b"]
        if len(ra) == 1 and len(rb) == 1 and ra[0][0] == rb[0][0]:
            (p, a), (_, b) = ra[0], rb[0]
            if a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]:   # a change in one spot: one shared rectangle
                u = (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))
                pl.regions = {"a": [(p, u)], "b": [(p, u)]}
    return places


# ---------------------------------------------------------------------------------------------
# compare: steps 1 to 8, no rendering

def compare(before: str, after: str, tmp: Path, boxes: list = ()) -> Result:
    pa, ta = resolve(before, tmp)
    pb, tb = resolve(after, tmp)
    A, B = check(before, pa, ta), check(after, pb, tb)
    res = Result(A, B, versions=versions())
    if A.sha == B.sha:
        res.identical = True
        return res
    ca, cb = Counter(), Counter()
    with ThreadPoolExecutor(max_workers=4) as ex:     # four poppler runs at once
        for f in [ex.submit(read, A, ca), ex.submit(read, B, cb), ex.submit(images, A, tmp), ex.submit(images, B, tmp)]:
            f.result()
    res.counts = ca + cb
    res.changes = classify(A, B, res.counts)
    res.changes += image_changes(A, B)
    extra = []
    for label, sa, sb in boxes:
        ga, gb = _box_arg(sa, A), _box_arg(sb, B)
        extra.append(Change("box", a_box=ga, b_box=gb, note=label))
    res.places = group(A, B, res.changes + extra)
    return res


def _box_arg(s: str, doc: Doc) -> tuple:
    m = re.fullmatch(r"(\d+):([\d.]+),([\d.]+),([\d.]+),([\d.]+)", s)
    if not m or not 1 <= int(m.group(1)) <= len(doc.sizes):
        raise Fail(f"--box {s}: expected PAGE:x0,y0,x1,y1 in points from the top left, page 1 to {len(doc.sizes)}")
    return (int(m.group(1)) - 1, tuple(float(v) for v in m.group(2, 3, 4, 5)))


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
            out.setdefault(box[0], []).append((box[1], style, c.note if c.kind == "box" else ""))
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
        elif style in ("del", "add", "move"):
            c = COLOR[style]
            d.rectangle([x0 - lw, y0 - lw, x1 + lw, y1 + lw], fill=c + (70,), outline=c + (255,), width=lw)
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
    return im if s >= 0.999 else im.resize((max(1, round(im.width * s)), max(1, round(im.height * s))), Image.BOX)


def place_image(pl: Place, res: Result, pages: dict, mk: dict) -> Image.Image:
    """Before beside after (or above it when the words would be too small), with the place number,
    the pages and the kinds of change on top."""
    sides = []
    for side, doc in (("a", res.a), ("b", res.b)):
        crops = []
        for p, (x0, y0, x1, y1) in pl.regions[side]:
            pg, k = pages[side].get(p), pages[side].dpi[p] / 72
            r = (round(x0 * k), round(y0 * k), round(x1 * k), round(y1 * k))
            crops.append(draw(pg.crop(r), mk[side].get(p, []), k, r[0], r[1]))
        sides.append(_stack(crops))
    a, b = sides
    s = min(1.0, (MAX_PX - 3 * GAP_PX) / (a.width + b.width))
    beside = WORD_PX * s >= MIN_WORD_PX
    if not beside:
        s = min(1.0, (MAX_PX - 2 * GAP_PX) / max(a.width, b.width))
    a, b = _fit(a, s), _fit(b, s)
    head = 56
    f = font(26)
    pa = ", ".join(res.a.label(p) for p, _ in pl.regions["a"]) or "—"
    pb = ", ".join(res.b.label(p) for p, _ in pl.regions["b"]) or "—"
    kinds = ", ".join(sorted({c.kind for c in pl.changes}))
    if beside:
        W, H = a.width + b.width + 3 * GAP_PX, head + max(a.height, b.height) + GAP_PX
        pos = [(GAP_PX, head), (2 * GAP_PX + a.width, head)]
    else:
        W, H = max(a.width, b.width) + 2 * GAP_PX, 2 * head + a.height + b.height + GAP_PX
        pos = [(GAP_PX, head), (GAP_PX, 2 * head + a.height)]
    out = Image.new("RGB", (max(W, 900), H), (245, 245, 245))
    d = ImageDraw.Draw(out)
    for (x, y), im, name, pages_s, col in ((pos[0], a, "before", pa, COLOR["del"]), (pos[1], b, "after", pb, COLOR["add"])):
        out.paste(im, (x, y))
        d.rectangle([x - 1, y - 1, x + im.width, y + im.height], outline=(150, 150, 150))
        tx = x + (70 if (x, y) == pos[0] else 0)
        d.text((tx, y - 12), f"{name}  {pages_s}", fill=col, font=f, anchor="lb")
    d.text((GAP_PX, pos[0][1] - 12), str(pl.number), fill=PLACE_BOX, font=font(34), anchor="lb")
    d.text((out.width - GAP_PX, pos[0][1] - 12), kinds, fill=(90, 90, 90), font=f, anchor="rb")
    return out


def overview_pairs(res: Result) -> list:
    """The page pairs to show, one overview each: the first before page and the first after page
    of each place, in the order of the places."""
    pairs: "OrderedDict" = OrderedDict()
    for pl in res.places:
        pa = pl.regions["a"][0][0] if pl.regions["a"] else None
        pb = pl.regions["b"][0][0] if pl.regions["b"] else None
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
    sheet = Image.new("RGB", (W, H), (120, 120, 120))
    d = ImageDraw.Draw(sheet)
    x = GAP_PX
    for (im, ks, p), side, doc, name in zip(panels, ("a", "b"), (res.a, res.b), ("before", "after")):
        sheet.paste(im, (x, head))
        title = f"{name}: {doc.label(p) if p is not None else '—'}   {ascii_if_no_font(Path(doc.name).name)}"
        d.text((x, head - 14), title[:90], fill="white", font=font(28), anchor="lb")
        if p is not None:
            for pl in res.places:
                for q, (x0, y0, x1, y1) in pl.regions[side]:
                    if q == p:
                        r = [x + x0 * ks, head + y0 * ks, x + x1 * ks, head + y1 * ks]
                        d.rectangle(r, outline=PLACE_BOX, width=3)
                        d.text((r[0] - 4, r[1]), str(pl.number), fill=PLACE_BOX, font=font(26), anchor="rt")
        x += im.width + GAP_PX
    return sheet


# ---------------------------------------------------------------------------------------------
# 10 write

def _short(s: str, n: int = 200) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def describe(res: Result, c: Change) -> str:
    A, B = res.a, res.b
    pa = ", ".join(A.label(p[0]) for p in c.spots["a"]) or "—"
    pb = ", ".join(B.label(p[0]) for p in c.spots["b"]) or "—"
    where = f"{pa} → {pb}"
    if c.kind == "image":
        return f"image     {where}   an embedded image {c.note}"
    if c.kind == "box":
        return f"box       {where}   {c.note}"
    if c.kind == "moved":
        return f"moved     {where}   \"{_short(text(B, c.b), 160)}\" ({len(c.b)} words)"
    if c.kind == "resized":
        return f"resized   {where}   \"{_short(text(B, c.b), 120)}\" ({c.note})"
    j0, j1 = (c.b[0], c.b[-1] + 1) if c.b else (c.b_at or 0, c.b_at or 0)
    before = text(B, range(max(0, j0 - 4), j0))
    after = text(B, range(j1, min(len(B.units), j1 + 4)))
    rem = f"[-{_short(text(A, c.a))}-]" if c.a else ""
    add = f"{{+{_short(text(B, c.b))}+}}" if c.b else ""
    return f"{c.kind:<9} {where}   {before} {rem}{add} {after}".rstrip()


def report(res: Result) -> str:
    A, B = res.a, res.b
    lines = [res.versions]
    for tag, d in (("before", A), ("after ", B)):
        lines.append(f"{tag}  {d.name}   sha256 {d.sha[:12]}  {d.time}  {d.npages} page{'s' if d.npages != 1 else ''}")
    if res.identical:
        lines += ["", "the inputs are identical"]
        return "\n".join(lines) + "\n"
    if A.npages != B.npages:
        lines.append(f"page count changed: {A.npages} → {B.npages}")
    kinds = Counter(c.kind for c in res.changes)
    if res.changes:
        lines.append(f"{len(res.places)} place{'s' if len(res.places) != 1 else ''}, {len(res.changes)} change"
                     f"{'s' if len(res.changes) != 1 else ''}: " + ", ".join(f"{k} {v}" for k, v in sorted(kinds.items())))
    else:
        lines.append("no change in the words or the embedded images")
    lines.append("")
    for pl in res.places:
        for c in pl.changes:
            lines.append(f"{pl.number:>3}  {describe(res, c)}")
    c = res.counts
    lines += ["", f"not marked: {c['spacing-only runs']} spacing-only run{'s' if c['spacing-only runs'] != 1 else ''}, "
                  f"{c['page numbers']} page numbers, {c['running heads']} running-head rows, "
                  f"{c['leader dots']} leader dots (both documents)",
              "not compared: changes in drawings that have no words"]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------------------------
# 11 explain each place in words

WORD_KINDS = ("removed", "added", "replaced")
VERDICT = {"words": ("Words changed", (196, 40, 40)),
           "figure": ("Figure changed", (214, 110, 0)),
           "size": ("Size changed, same words", (40, 90, 220)),
           "box": ("Marked by hand", (40, 90, 220)),
           "layout": ("Layout only: no word changed", (105, 105, 105))}
COUNT_PHRASE = {"words": "with changed words", "figure": "with a changed figure", "size": "with changed sizes",
                "box": "marked by hand", "layout": "layout only (no word changed)"}


@dataclass
class Explanation:
    verdict: str                                   # a key of VERDICT
    sentences: list = field(default_factory=list)
    zoom: object = None                            # an image: the area of a changed figure that differs
    why: str = ""                                  # --explain / --note: why the change was made, from its author


def _disp(s: str) -> str:
    """Math letters (𝜌, 𝑘, ℎ) as plain letters, which the explanation fonts can draw."""
    return "".join(unicodedata.normalize("NFKC", ch) if 0x1D400 <= ord(ch) <= 0x1D7FF or ch == "ℎ" else ch for ch in s)


def _q(s: str, n: int = 80) -> str:
    s = _disp(s)
    return "“" + (s if len(s) <= n else s[: n - 1] + "…") + "”"


def _nw(n: int) -> str:
    return f"{n} word{'s' if n != 1 else ''}"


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


def _zoom(c: Change) -> tuple:
    """For a replaced figure image: (picture, sentence). The same size: the whole images with the
    area that differs boxed, and that area enlarged. Another size: the two images side by side."""
    try:
        a, b = (Image.open(f).convert("RGB") for f in (c.a_img, c.b_img))
    except (OSError, TypeError, AttributeError):
        return None, ""
    panel = (IMG_W - 3 * GAP_PX) // 2
    if a.size != b.size:
        ims = [_fit(im, min(1.0, panel / im.width, 500 / im.height)) for im in (a, b)]
        out = Image.new("RGB", (IMG_W, 50 + max(i.height for i in ims) + GAP_PX), "white")
        d = ImageDraw.Draw(out)
        for k, (im, name, col) in enumerate(zip(ims, ("before", "after"), (COLOR["del"], COLOR["add"]))):
            x = GAP_PX + k * (panel + GAP_PX)
            _tdraw(d, x, 6, f"{name}: the whole image", 26, col)
            out.paste(im, (x, 50))
        return out, f"The image size changed: {a.width} × {a.height} → {b.width} × {b.height} px."
    box = ImageChops.difference(a, b).convert("L").point(lambda v: 255 if v > 40 else 0).getbbox()
    if not box:
        return None, "The two images differ only in faint colours."
    pad = max(6, round(0.03 * max(a.size)))
    x0, y0, x1, y1 = max(0, box[0] - pad), max(0, box[1] - pad), min(a.width, box[2] + pad), min(a.height, box[3] + pad)
    s = min(1.0, panel / a.width, 380 / a.height)
    z = min(4.0, panel / (x1 - x0), 220 / (y1 - y0))
    head = 50
    small = [_fit(im, s) for im in (a, b)]
    crops = [im.crop((x0, y0, x1, y1)).resize((max(1, round((x1 - x0) * z)), max(1, round((y1 - y0) * z))), Image.LANCZOS)
             for im in (a, b)]
    out = Image.new("RGB", (IMG_W, 2 * head + small[0].height + crops[0].height + 2 * GAP_PX), "white")
    d = ImageDraw.Draw(out)
    for k, (sm, cr, name, col) in enumerate(zip(small, crops, ("before", "after"), (COLOR["del"], COLOR["add"]))):
        x = GAP_PX + k * (panel + GAP_PX)
        _tdraw(d, x, 6, f"{name}: the whole image", 26, col)
        out.paste(sm, (x, head))
        d.rectangle([x + x0 * s, head + y0 * s, x + x1 * s, head + y1 * s], outline=col, width=4)
        y2 = head + sm.height + GAP_PX + head
        _tdraw(d, x, y2 - head + 6, f"{name}: the boxed area, enlarged", 26, col)
        out.paste(cr, (x, y2))
        d.rectangle([x - 2, y2 - 2, x + cr.width + 1, y2 + cr.height + 1], outline=col, width=4)
    share = (box[2] - box[0]) * (box[3] - box[1]) / (a.width * a.height)
    return out, ("Only the boxed area of the image differs." if share < 0.5 else "Most of the image differs.")


def explain(res: Result, whys: dict | None = None, moved: dict | None = None) -> dict:
    """Place number -> Explanation: why the change was made, from whys (the --explain file and
    --note, written by the person or agent who made the changes; the tool cannot know a reason),
    a verdict, and a short summary of what changed. The page images on the left already show what
    changed, so the summary is one line and does not repeat the marked text."""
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
        for c in pl.changes:
            if c.kind == "image":
                s.append({"replaced": "The figure image changed.", "added": "A new figure image.",
                          "removed": "A figure image was removed."}[c.note])
                if c.note == "replaced":
                    ex.zoom, more = _zoom(c)
                    s += [more] if more else []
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
            s.append(f"{_nw(n_moved)} only moved: the other side has them at {where}. They are blue, not red or green.")
        exact = [c for c in pl.changes if c.kind == "moved"]
        if exact:
            s.append(f"{_nw(sum(len(c.b) for c in exact))} moved to another place in the reading order.")
        if verdict == "layout":
            s.append("No word changed. The text flow moved these words, for example past a table or a figure.")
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
    "missing": ((180, 90, 0), None, False, False)}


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
        self.text([(w, style) for w in s.split(" ") if w], **kw)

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
        if cut:
            _tdraw(d, 0, h - 40, "… (the image shows the rest)", 24, STYLES["label"][0])
        return im


def _explanation_column(pl: Place, res: Result, ex: Explanation) -> Image.Image:
    col = Column(TEXT_W)
    pa = ", ".join(res.a.label(p) for p, _ in pl.regions["a"]) or "—"
    pb = ", ".join(res.b.label(p) for p, _ in pl.regions["b"]) or "—"
    col.text([(f"Place {pl.number}", "head")], size=40, after=0)
    col.plain(f"before {pa}  →  after {pb}", "label", size=24, after=14)
    col.badge(*VERDICT[ex.verdict])
    if ex.why or ex.verdict != "layout":
        col.plain("Why", "head", size=30, after=4)
        if ex.why:
            col.plain(_disp(ex.why), after=18)
        else:
            col.plain("No explanation was given for this place. Give one with --explain.", "missing", after=18)
    col.plain("What changed", "label", size=23, after=2)
    for s in ex.sentences:
        col.plain(s, "ctx", size=24, after=6)
    return col.render(CONTENT_H)


class Book:
    """Report pages of PAGE_W x PAGE_H px: rows are put one under the other, and a row that does
    not fit starts a new page."""

    def __init__(self, foot: str):
        self.pages, self.page, self.y, self.foot = [], None, 0, foot

    def new(self) -> None:
        self.page = Image.new("RGB", (PAGE_W, PAGE_H), "white")
        self.pages.append(self.page)
        self.y = MARGIN

    def room(self) -> int:
        return PAGE_H - MARGIN - FOOT - self.y

    def heading(self, title: str, sub: str = "", need: int = 300) -> None:
        """A section title; it starts a new page when less than `need` px would stay under it."""
        col = Column(PAGE_W - 2 * MARGIN)
        col.text([(title, "head")], size=46, after=6)
        if sub:
            col.plain(sub, "label", size=28, after=10)
        if self.page is None or self.room() < col.y + need:
            self.new()
        self.page.paste(col.render(CONTENT_H), (MARGIN, self.y))
        self.y += col.y + 16

    def row(self, left: Image.Image, right: Image.Image) -> None:
        h = max(left.height, right.height)
        if self.page is None or h > self.room():
            self.new()
        self.page.paste(left, (MARGIN, self.y))
        self.page.paste(right, (PAGE_W - MARGIN - TEXT_W, self.y))
        self.y += h + ROW_GAP // 2
        ImageDraw.Draw(self.page).line([(MARGIN, self.y), (PAGE_W - MARGIN, self.y)], fill=(205, 205, 205), width=2)
        self.y += ROW_GAP // 2

    def finish(self) -> None:
        n = len(self.pages)
        for i, pg in enumerate(self.pages, 1):
            d = ImageDraw.Draw(pg)
            y = PAGE_H - MARGIN - 20
            _tdraw(d, MARGIN, y, _shorten_line(self.foot, PAGE_W - 2 * MARGIN - 300, 22), 22, (140, 140, 140))
            right = f"page {i} of {n}"
            _tdraw(d, PAGE_W - MARGIN - _tw(right, 22), y, right, 22, (140, 140, 140))


def _vstack(a: Image.Image, b: Image.Image) -> Image.Image:
    out = Image.new("RGB", (max(a.width, b.width), a.height + GAP_PX + b.height), "white")
    out.paste(a, (0, 0))
    out.paste(b, (0, a.height + GAP_PX))
    return out


def _place_rows(book: Book, pl: Place, res: Result, ex: Explanation, img: Image.Image, max_h: int) -> None:
    """One place: its image on the left, its explanation on the right. An image too tall for a page
    goes on in the next rows."""
    s = min(1.0, IMG_W / img.width, max_h / img.height) if max_h < CONTENT_H else min(1.0, IMG_W / img.width)
    if img.height * s > CONTENT_H and img.height * s <= 1.4 * CONTENT_H:
        s *= CONTENT_H / (img.height * s)          # a little too tall: a little smaller, not cut
    left = _fit(img, s)
    if ex.zoom is not None:
        left = _vstack(left, ex.zoom)
    right = _explanation_column(pl, res, ex)
    for k, y in enumerate(range(0, left.height, CONTENT_H)):
        part = left.crop((0, y, left.width, min(left.height, y + CONTENT_H)))
        if k == 0:
            book.row(part, right)
        else:
            col = Column(TEXT_W)
            col.plain(f"Place {pl.number}, continued", "label", size=26)
            book.row(part, col.render(CONTENT_H))


def _middle(s: str, width: int, size: int) -> str:
    if _tw(s, size) <= width:
        return s
    k = len(s) // 2
    while k > 4 and _tw(s[:k // 2] + " … " + s[-(k // 2):], size) > width:
        k -= 2
    return s[:k // 2] + " … " + s[-(k // 2):]


def cover(book: Book, res: Result, exps: dict) -> None:
    """The first page: the two files, the numbers, the colour key, how to read, and the index."""
    A, B = res.a, res.b
    W = PAGE_W - 2 * MARGIN
    book.new()
    d = ImageDraw.Draw(book.page)
    y = MARGIN
    _tdraw(d, MARGIN, y, "What changed between the two PDFs", 58, (20, 20, 20), bold=True)
    y += 92
    bw = (W - 40) // 2
    for k, (doc, name, col) in enumerate(((A, "Before", COLOR["del"]), (B, "After", COLOR["add"]))):
        x = MARGIN + k * (bw + 40)
        d.rounded_rectangle([x, y, x + bw, y + 176], radius=14, outline=col, width=4)
        _tdraw(d, x + 26, y + 18, name, 34, col, bold=True)
        _tdraw(d, x + 26, y + 70, _middle(ascii_if_no_font(doc.name), bw - 52, 26), 26, (30, 30, 30))
        _tdraw(d, x + 26, y + 116, f"{doc.npages} page{'s' if doc.npages != 1 else ''}  ·  {doc.time}  ·  "
                                   f"SHA-256 {doc.sha[:12]}", 24, (105, 105, 105))
    y += 210
    cnt = Counter(e.verdict for e in exps.values())
    if res.places:
        parts = [f"{cnt[k]} {COUNT_PHRASE[k]}" for k in ("words", "figure", "size", "box", "layout") if cnt[k]]
        head = f"{len(res.places)} place{'s' if len(res.places) != 1 else ''}: " + ", ".join(parts) + "."
    else:
        head = "No change in the words or the embedded images."
    col = Column(W)
    col.plain(head, "head", size=40, after=8)
    if A.npages != B.npages:
        col.plain(f"The page count changed: {A.npages} → {B.npages}.", "plain", size=30, after=8)
    col.plain("Each place shows the before page on the left and the after page on the right, with the "
              "changes marked. Beside it is why the change was made, as its author explained it, and one "
              "line on what changed. Places with changed words or figures come "
              "first, in page order. Layout-only places follow: the same words at another place, which you "
              "can skip. The page overviews at the end show where each place is on its page.", "plain", size=28, after=10)
    book.page.paste(col.render(CONTENT_H), (MARGIN, y))
    y += col.y + 10
    x = MARGIN
    for label, kind in (("removed", "del"), ("added", "add"), ("moved, or another size", "move"),
                        ("a figure image that changed", "image")):
        c = COLOR[kind]
        if kind == "image":
            d.rectangle([x, y + 6, x + 52, y + 36], outline=c, width=5)
        else:
            d.rectangle([x, y + 6, x + 52, y + 36], fill=tuple(int(v * 0.3 + 255 * 0.7) for v in c), outline=c, width=3)
        x = _tdraw(d, x + 66, y + 4, label, 28, (40, 40, 40)) + 60
    y += 70
    foot = [res.versions,
            f"Not marked: {res.counts['spacing-only runs']} spacing-only runs, {res.counts['page numbers']} page numbers, "
            f"{res.counts['running heads']} running-head rows, {res.counts['leader dots']} leader dots (both documents). "
            "Not compared: the lines of drawings that have no words; a changed figure image is found as a whole."]
    foot_h = 2 * 40 + 20
    rows = [(pl, exps[pl.number]) for pl in res.places]
    cols = (150, 380, 520)                         # place, pages, verdict; the summary takes the rest

    def header(y):
        for (label, dx) in zip(("Place", "Before → after", "What", "Summary"), (0, cols[0], cols[0] + cols[1], sum(cols))):
            _tdraw(d, MARGIN + dx, y, label, 26, (110, 110, 110), bold=True)
        d.line([(MARGIN, y + 44), (PAGE_W - MARGIN, y + 44)], fill=(180, 180, 180), width=2)
        return y + 54
    if rows:
        y = header(y)
    for i, (pl, ex) in enumerate(rows):
        limit = PAGE_H - MARGIN - FOOT - (foot_h if len(book.pages) == 1 else 0)
        if y + 44 > limit:
            book.new()
            d = ImageDraw.Draw(book.page)
            _tdraw(d, MARGIN, MARGIN, "Index, continued", 34, (20, 20, 20), bold=True)
            y = header(MARGIN + 64)
        label, color = VERDICT[ex.verdict]
        pa = ", ".join(A.label(p) for p, _ in pl.regions["a"]) or "—"
        pb = ", ".join(B.label(p) for p, _ in pl.regions["b"]) or "—"
        _tdraw(d, MARGIN, y, str(pl.number), 26, (20, 20, 20), bold=True)
        _tdraw(d, MARGIN + cols[0], y, _shorten_line(f"{pa} → {pb}", cols[1] - 20, 26), 26, (60, 60, 60))
        d.rounded_rectangle([MARGIN + cols[0] + cols[1], y + 2, MARGIN + cols[0] + cols[1] + 14, y + 30], radius=4, fill=color)
        _tdraw(d, MARGIN + cols[0] + cols[1] + 26, y, _shorten_line(label, cols[2] - 40, 26), 26, color)
        summary = ex.why or (ex.sentences[0] if ex.sentences else "")
        _tdraw(d, MARGIN + sum(cols), y, _shorten_line(_disp(summary), W - sum(cols), 26), 26, (40, 40, 40))
        y += 44
    fd = ImageDraw.Draw(book.pages[0])
    fy = PAGE_H - MARGIN - FOOT - foot_h + 20
    for line in foot:
        _tdraw(fd, MARGIN, fy, _shorten_line(line, W, 22), 22, (130, 130, 130))
        fy += 40
    book.y = PAGE_H                                # the places start on a new page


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


def write_pdf(pages: list, path: Path, title: str) -> None:
    """Each page image as one page of a PDF at PAGE_DPI. The rows are compressed without loss, so
    the text in the images stays sharp (JPEG, Pillow's own PDF writer, blurs it)."""
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as ex:
        parts = list(ex.map(_png_parts, pages))
    objs, kids = [b"", b""], []
    for w, h, bits, plte, data in parts:
        pw, ph = w * 72 / PAGE_DPI, h * 72 / PAGE_DPI
        space = b"[/Indexed /DeviceRGB %d <%s>]" % (len(plte) // 3 - 1, plte.hex().upper().encode())
        objs.append(b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace %s "
                    b"/BitsPerComponent %d /Filter /FlateDecode /DecodeParms << /Predictor 15 /Colors 1 "
                    b"/BitsPerComponent %d /Columns %d >> /Length %d >>\nstream\n" % (w, h, space, bits, bits, w, len(data))
                    + data + b"\nendstream")
        content = b"q %.2f 0 0 %.2f 0 0 cm /Im0 Do Q" % (pw, ph)
        objs.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
        objs.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %.2f %.2f] /Resources << /XObject << /Im0 %d 0 R >> >> "
                    b"/Contents %d 0 R >>" % (pw, ph, len(objs) - 1, len(objs)))
        kids.append(len(objs))
    objs[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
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
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(bytes(out))
    tmp.replace(path)                              # a reader never sees a half-written file


def write(res: Result, out: Path, tmp: Path, whys: dict | None = None) -> Path | None:
    """The report PDF: the summary page with the index, the places with changed words or figures,
    the layout-only places, and the page overviews. No file for identical inputs."""
    path = out if out.suffix.lower() == ".pdf" else out / "visdiff.pdf"
    if out.suffix.lower() != ".pdf" and out.is_dir():
        for old in [*out.glob("overview-*.png"), *out.glob("place-*.png"), *out.glob("changes.txt")]:
            old.unlink()                           # the files that visdiff 0.1 wrote into the folder
    if res.identical:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    moved = moved_parts(res)
    exps = explain(res, whys, moved)
    res.unexplained = [n for n, e in exps.items() if e.verdict != "layout" and not e.why]
    book = Book(f"visdiff  ·  {Path(res.a.name).name}  →  {Path(res.b.name).name}")
    cover(book, res, exps)
    if res.places:
        need_pages = {"a": {p for pl in res.places for p, _ in pl.regions["a"]},
                      "b": {p for pl in res.places for p, _ in pl.regions["b"]}}
        pages = {"a": Pages(res.a, need_pages["a"], tmp, "a"), "b": Pages(res.b, need_pages["b"], tmp, "b")}
        mk = {"a": marks(res, "a", moved), "b": marks(res, "b", moved)}
        # Pillow and zlib release the interpreter lock, so the images are made in threads
        with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as ex:
            placed = list(ex.map(lambda pl: place_image(pl, res, pages, mk), res.places))
            views = list(ex.map(lambda pair: overview(res, pages, mk, *pair), overview_pairs(res)))
        imgs = {pl.number: im for pl, im in zip(res.places, placed)}
        main = [pl for pl in res.places if exps[pl.number].verdict != "layout"]
        rest = [pl for pl in res.places if exps[pl.number].verdict == "layout"]
        if main:
            book.heading("Changed words and figures",
                         f"{len(main)} place{'s' if len(main) != 1 else ''}, in page order. Before page on the left, "
                         "after page on the right. Red: removed. Green: added. Blue: moved. Orange: a figure image "
                         "that changed.")
            for pl in main:
                _place_rows(book, pl, res, exps[pl.number], imgs[pl.number], CONTENT_H)
        if rest:
            book.heading("Layout only: no word changed",
                         f"{len(rest)} place{'s' if len(rest) != 1 else ''}. The same words are on both sides: the text "
                         "flow moved them, for example past a table or a figure. You can skip these places.")
            for pl in rest:
                _place_rows(book, pl, res, exps[pl.number], imgs[pl.number], LAYOUT_MAX_H)
        book.heading("Page overviews", "One image for each changed page pair: the before page on the left, the "
                     "after page on the right. Each place is boxed and numbered.", need=int(0.6 * CONTENT_H))
        for k, im in enumerate(views, 1):
            if k > 1 or book.room() < 0.6 * CONTENT_H:
                book.new()
            s = min(1.0, (PAGE_W - 2 * MARGIN) / im.width, (book.room() - 60) / im.height)
            col = Column(PAGE_W - 2 * MARGIN)
            col.plain(f"Overview {k} of {len(views)}", "label", size=26, after=6)
            book.page.paste(col.render(100), (MARGIN, book.y))
            book.y += col.y
            small = _fit(im, s)
            book.page.paste(small, (MARGIN + (PAGE_W - 2 * MARGIN - small.width) // 2, book.y))
            book.y += small.height + ROW_GAP
    book.finish()
    write_pdf(book.pages, path, f"visdiff: {Path(res.a.name).name} → {Path(res.b.name).name}")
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
    ap = argparse.ArgumentParser(prog="visdiff", description="Compare two built PDFs and explain what changed on the page, in one PDF.")
    ap.add_argument("before", nargs="?", help="file path, or REV:PATH for a file at a git revision")
    ap.add_argument("after", nargs="?")
    ap.add_argument("-o", "--out", type=Path,
                    help="the PDF to write; a path that does not end in .pdf is a folder, and the file in it is "
                         "visdiff.pdf (default: a new file under the temporary folder)")
    ap.add_argument("--open", action="store_true", help="open the PDF in the default viewer")
    ap.add_argument("--explain", type=Path, metavar="FILE",
                    help="required when the PDFs differ: why each change was made, written by the person or agent "
                         "who made it, one line per place, 'PLACE: text', where PLACE is a number, a range 4-9 or a "
                         "list 3,5,7-9. Every place with changed words or figures needs a line. Place numbers are "
                         "those of a first run without --explain, which prints them and writes no report")
    ap.add_argument("--note", nargs=2, action="append", default=[], metavar=("PLACE", "TEXT"),
                    help="why the change at one place was made: the same as one line of --explain")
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
            out = args.out or Path(tempfile.gettempdir()) / "visdiff" / (
                time.strftime("%Y%m%d-%H%M%S") + f"-{Path(args.before).stem[:30]}-vs-{Path(args.after).stem[:30]}.pdf".replace(":", "_"))
            unknown = sorted(set(whys) - {pl.number for pl in res.places})
            if unknown:
                print(f"visdiff: warning: no place {', '.join(map(str, unknown))}; the explanation is not used",
                      file=sys.stderr)
            # A report must say why each change was made, and only its author can: --explain is required
            # when a place has changed words or figures, and every such place needs a line. The list is
            # printed first, because the place numbers come from this run.
            exps = explain(res, whys)
            changed = [n for n, e in exps.items() if e.verdict != "layout"]
            gaps = [n for n in changed if not exps[n].why]
            if changed and (not args.explain or gaps):
                sys.stdout.write(report(res))
                listed = ", ".join(map(str, gaps or changed))
                if not args.explain:
                    raise Fail(f"no report written: --explain FILE is required. Write one line 'PLACE: why' for each "
                               f"place with changed words or figures ({listed}) and run again with --explain FILE.")
                raise Fail(f"no report written: no explanation for place{'s' if len(gaps) != 1 else ''} {listed}. "
                           "Add a line 'PLACE: why' for each to the --explain file.")
            path = write(res, out, tmp, whys)
        sys.stdout.write(report(res))
        if path:
            print(f"output: {path}")
        if args.open and path:
            opener = _opener()
            if opener:
                subprocess.run([opener, str(path)])
            else:
                print("visdiff: warning: no program to open the PDF (open or xdg-open); nothing opened", file=sys.stderr)
        return 1 if res.changes else 0
    except Fail as e:
        print(f"visdiff: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
