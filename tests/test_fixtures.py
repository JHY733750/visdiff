"""Tests on the example pair in examples/: a two-column note built with XeLaTeX, with English and
Korean text, Roman and Arabic page numbers, a running head, a table and a figure.

The PDFs are committed, so these tests never skip. examples/expected.txt lists the planted edits.
The tests check both directions: every planted edit is found on its printed page, and every change
that visdiff reports is a planted edit. Text that only flowed to another column or page must not
be reported.
"""
import re
import subprocess
import time
import unicodedata
from pathlib import Path

import visdiff as v

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
BEFORE, AFTER = EXAMPLES / "before.pdf", EXAMPLES / "after.pdf"


def flat(s: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s))


def expected() -> list:
    """(kind, page, phrase) for each line of examples/expected.txt."""
    out = []
    for line in (EXAMPLES / "expected.txt").read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            head, phrase = line.split(":", 1)
            kind, page = head.split()
            out.append((kind, page, flat(phrase)))
    return out


def compare(tmp_path, a=BEFORE, b=AFTER):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return v.compare(str(a), str(b), work)


def pages(doc, spots) -> set:
    return {doc.labels.get(p, str(p + 1)) for p, *_ in spots}


def matches(res, change, kind, page, phrase) -> bool:
    """Whether a change reported by visdiff is the planted edit (kind, page, phrase)."""
    if kind == "image":
        return change.kind == "image" and page in pages(res.b, change.spots["b"])
    if kind == "moved":
        return change.kind == "moved" and phrase in flat(v.text(res.b, change.b))
    if kind == "removed":
        return change.kind in ("removed", "replaced") and phrase in flat(v.text(res.a, change.a)) \
            and page in pages(res.a, change.spots["a"])
    return change.kind in ("added", "replaced") and phrase in flat(v.text(res.b, change.b)) \
        and page in pages(res.b, change.spots["b"])


def test_the_expected_list_agrees_with_the_pdfs():
    """The list is checked against the PDFs themselves, so that a wrong list cannot pass unseen:
    a removed phrase is more often in the before PDF than in the after PDF, and so on. -raw keeps
    the order in which the text was written, column by column; the default order mixes the columns."""
    text_a, text_b = (flat(subprocess.run([v.need("pdftotext"), "-raw", str(p), "-"], capture_output=True,
                                          text=True, check=True).stdout) for p in (BEFORE, AFTER))
    for kind, _, phrase in expected():
        if kind == "removed":
            assert text_a.count(phrase) > text_b.count(phrase), phrase
        elif kind == "added":
            assert text_b.count(phrase) > text_a.count(phrase), phrase
        elif kind == "moved":
            assert text_a.count(phrase) == text_b.count(phrase) == 1, phrase


def test_the_example_compared_with_itself_is_identical(tmp_path):
    assert compare(tmp_path, BEFORE, BEFORE).identical


def test_every_planted_edit_is_found_on_its_printed_page(tmp_path):
    res = compare(tmp_path)
    missing = [e for e in expected() if not any(matches(res, c, *e) for c in res.changes)]
    assert not missing, f"not found by visdiff: {missing}"


def test_every_reported_change_is_a_planted_edit(tmp_path):
    """Fails when the reading order mixes the two columns: text that only flowed comes out as
    edits. (pdftotext joins lines of the two columns whose baselines agree; before this was
    handled, 37 changes were reported here instead of 8.)"""
    res = compare(tmp_path)

    def planted(c) -> bool:
        # a replaced change needs both sides listed: a removed line and an added line
        kinds = ("removed", "added") if c.kind == "replaced" else (c.kind,)
        return all(any(matches(res, c, *e) for e in expected() if e[0] == k) for k in kinds)
    extra = [f"{c.kind}: {v.text(res.a, c.a)[:60]!r} -> {v.text(res.b, c.b)[:60]!r}"
             for c in res.changes if not planted(c)]
    assert not extra, "reported, but not a planted edit:\n" + "\n".join(extra)


def test_the_report_is_written_in_less_than_30_s(tmp_path):
    why = tmp_path / "why.txt"                     # the second run of the workflow: a reason for each place
    why.write_text("".join(f"{pl.number}: test reason\n" for pl in compare(tmp_path).places))
    out = tmp_path / "report.pdf"
    t0 = time.perf_counter()
    assert v.main([str(BEFORE), str(AFTER), "-o", str(out), "--explain", str(why)]) == 1
    assert time.perf_counter() - t0 < 30
    assert out.read_bytes()[:5] == b"%PDF-"
