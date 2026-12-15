"""Tests on PDFs made by pdfgen.py: one planted change each, and the result it must give.

These tests never skip: they need only poppler and Pillow.
"""
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pytest
from PIL import Image, ImageChops

import visdiff as v
from pdfgen import column, words, write_pdf

TEXT = words(0, 120)          # 20 lines of distinct words t000 ... t119


def page(lines, x=50, top=60, **kw):
    return {"text": column(x, top, lines, **kw)}


def compare(tmp_path, a, b, boxes=()):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return v.compare(str(a), str(b), work, boxes)


def explained(tmp_path, a, b) -> list:
    """['--explain', FILE] with a reason for every place of a and b: the second run of the workflow,
    after the first run printed the places."""
    why = tmp_path / "why.txt"
    why.write_text("".join(f"{pl.number}: test reason {pl.number}\n" for pl in compare(tmp_path, a, b).places))
    return ["--explain", str(why)]


def kinds(res):
    return Counter(c.kind for c in res.changes)


def pair(tmp_path, before, after, **kw):
    return write_pdf(tmp_path / "a.pdf", before, **kw), write_pdf(tmp_path / "b.pdf", after, **kw)


def test_the_same_file_twice_is_reported_identical_and_draws_nothing(tmp_path, capsys):
    a = write_pdf(tmp_path / "a.pdf", [page(TEXT)])
    assert v.main([str(a), str(a), "-o", str(tmp_path / "out")]) == 0
    assert "the inputs are identical" in capsys.readouterr().out
    assert not (tmp_path / "out").exists()                # no report for identical files


def test_the_same_content_in_other_bytes_is_no_change(tmp_path, capsys):
    a = write_pdf(tmp_path / "a.pdf", [page(TEXT)], producer="one")
    b = write_pdf(tmp_path / "b.pdf", [page(TEXT)], producer="two")
    assert v.main([str(a), str(b), "-o", str(tmp_path / "out")]) == 0
    out = capsys.readouterr().out
    assert "no change in the words" in out and "identical" not in out


def test_a_replaced_word_is_one_replaced_change(tmp_path):
    after = list(TEXT)
    after[5] = after[5].replace("t031", "XYZ")
    res = compare(tmp_path, *pair(tmp_path, [page(TEXT)], [page(after)]))
    assert [(c.kind, v.text(res.a, c.a), v.text(res.b, c.b)) for c in res.changes] == [("replaced", "t031", "XYZ")]


def test_of_three_equal_numbers_in_a_row_the_one_that_went_is_marked(tmp_path):
    def table(xs):
        return {"text": column(50, 60, TEXT[:3]) + [(x, 120, 10, "0") for x in xs] + column(50, 160, TEXT[3:6])}
    res = compare(tmp_path, *pair(tmp_path, [table([200, 300, 400])], [table([300, 400])]))
    assert [c.kind for c in res.changes] == ["removed"]
    assert res.a.words[res.a.units[res.changes[0].a[0]].words[0]].box[0] == pytest.approx(200, abs=1)


def test_two_words_that_change_places_are_one_move(tmp_path):
    after = list(TEXT)
    after[5] = "t030 t032 t031 t033 t034 t035"
    res = compare(tmp_path, *pair(tmp_path, [page(TEXT)], [page(after)]))
    assert kinds(res) == {"moved": 1}


def test_a_paragraph_moved_to_the_other_column_is_one_move(tmp_path):
    left, right, para = words(0, 60), words(60, 60), words(200, 18)
    before = {"text": column(50, 60, left[:5] + para + left[5:]) + column(320, 60, right)}
    after = {"text": column(50, 60, left) + column(320, 60, right + para)}
    res = compare(tmp_path, *pair(tmp_path, [before], [after]))
    assert kinds(res) == {"moved": 1}
    assert v.text(res.b, res.changes[0].b) == " ".join(para)


def test_text_pushed_onto_the_next_page_is_no_change(tmp_path):
    body = words(0, 420)        # 70 lines

    def doc(split):
        return [{"text": column(50, 60, body[:split]) + [(290, 810, 10, "- 1 -")]},
                {"text": column(50, 60, body[split:]) + [(290, 810, 10, "- 2 -")]}]
    res = compare(tmp_path, *pair(tmp_path, doc(45), doc(38)))
    assert res.changes == []
    assert res.counts["page numbers"] == 4
    assert res.a.labels == {0: "1", 1: "2"}


def test_a_new_page_is_no_change_in_the_words_but_is_reported(tmp_path, capsys):
    a, b = pair(tmp_path, [page(TEXT)], [page(TEXT[:12]), page(TEXT[12:])])
    assert v.main([str(a), str(b), "-o", str(tmp_path / "out")]) == 0
    assert "page count changed: 1 → 2" in capsys.readouterr().out


def test_a_larger_line_is_one_resized_change(tmp_path):
    items = column(50, 60, TEXT)
    bigger = [(x, top, 14 if k == 5 else sz, s) for k, (x, top, sz, s) in enumerate(items)]
    res = compare(tmp_path, *pair(tmp_path, [{"text": items}], [{"text": bigger}]))
    assert kinds(res) == {"resized": 1}
    assert len(res.changes[0].b) == 6


def test_a_change_of_spacing_only_is_not_marked_but_counted(tmp_path, capsys):
    after = list(TEXT)
    after[5] = "t030 t03 1 t032 t033 t034 t035"
    a, b = pair(tmp_path, [page(TEXT)], [page(after)])
    assert v.main([str(a), str(b), "-o", str(tmp_path / "out")]) == 0
    assert "not marked: 1 spacing-only run," in capsys.readouterr().out


def test_a_cut_off_pdf_stops_with_status_2_and_names_the_file(tmp_path, capsys):
    a = write_pdf(tmp_path / "a.pdf", [page(TEXT)])
    cut = tmp_path / "cut.pdf"
    cut.write_bytes(a.read_bytes()[: a.stat().st_size // 2])
    assert v.main([str(a), str(cut), "-o", str(tmp_path / "out")]) == 2
    assert "cut.pdf" in capsys.readouterr().err


def test_the_report_of_an_a0_page_is_one_pdf_and_nothing_else(tmp_path):
    left, right = words(0, 240, 5), words(300, 240, 5)

    def a0(lt, rt):
        return [{"text": column(85, 450, lt, size=33, lead=46) + column(1227, 450, rt, size=33, lead=46)}]
    lt, rt = list(left), list(right)
    lt[3] = lt[3].replace("t016", "CHANGED")
    rt[30] = rt[30].replace("t451", "OTHER")
    a, b = pair(tmp_path, a0(left, right), a0(lt, rt), size=(2384, 3370))
    assert v.main([str(a), str(b), "-o", str(tmp_path / "out")] + explained(tmp_path, a, b)) == 1
    assert [f.name for f in (tmp_path / "out").iterdir()] == ["visdiff.pdf"]
    info = subprocess.run([v.need("pdfinfo"), str(tmp_path / "out" / "visdiff.pdf")], capture_output=True, text=True)
    assert info.returncode == 0
    assert int(re.search(r"^Pages:\s+(\d+)", info.stdout, re.M).group(1)) >= 2   # summary with an overview, places


def test_rev_path_reads_a_committed_file_and_a_missing_path_is_status_2(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run(git[:3] + ["init", "-q"], check=True)
    write_pdf(repo / "a.pdf", [page(TEXT)])
    subprocess.run(git + ["add", "a.pdf"], check=True)
    subprocess.run(git + ["commit", "-qm", "one"], check=True)
    after = list(TEXT)
    after[2] = after[2].replace("t013", "NEW")
    write_pdf(repo / "a.pdf", [page(after)])
    subprocess.run(git + ["commit", "-qam", "two"], check=True)
    monkeypatch.chdir(repo)
    assert v.main(["HEAD~1:a.pdf", "HEAD:a.pdf", "-o", str(tmp_path / "out")]
                  + explained(tmp_path, "HEAD~1:a.pdf", "HEAD:a.pdf")) == 1
    assert "\treplaced\tt013\tNEW" in capsys.readouterr().out
    assert v.main(["HEAD~1:missing.pdf", "HEAD:a.pdf", "-o", str(tmp_path / "out")]) == 2
    assert "missing.pdf" in capsys.readouterr().err


def test_open_without_a_viewer_warns_and_keeps_the_exit_status(tmp_path, monkeypatch, capsys):
    after = list(TEXT)
    after[1] = after[1].replace("t007", "NEW")
    a, b = pair(tmp_path, [page(TEXT)], [page(after)])
    monkeypatch.setattr(v, "_opener", lambda: None)
    assert v.main([str(a), str(b), "-o", str(tmp_path / "out"), "--open"] + explained(tmp_path, a, b)) == 1
    assert "no program to open the PDF" in capsys.readouterr().err


def test_a_replaced_image_is_one_image_change(tmp_path):
    def doc(rgb, x=100, top=400):
        return [{"text": column(50, 60, TEXT[:10]), "images": [(x, top, 100, 100, rgb)]}]
    res = compare(tmp_path, *pair(tmp_path, doc((200, 0, 0)), doc((0, 0, 200))))
    assert kinds(res) == {"image": 1}
    assert res.changes[0].note == "replaced"


def test_an_image_that_only_moved_is_no_change(tmp_path):
    def doc(x, top):
        return [{"text": column(50, 60, TEXT[:10]), "images": [(x, top, 100, 100, (200, 0, 0))]}]
    res = compare(tmp_path, *pair(tmp_path, doc(100, 400), doc(300, 550)))
    assert res.changes == []


def test_a_box_by_hand_is_a_place_but_not_a_change(tmp_path, capsys):
    a, b = pair(tmp_path, [page(TEXT)], [page(TEXT)], producer="x")
    b.write_bytes(b.read_bytes().replace(b"(x)", b"(y)"))
    why = tmp_path / "why.txt"                     # a box marks a change that its author can explain
    why.write_text("1: The inset figure was redrawn.\n")
    assert v.main([str(a), str(b), "-o", str(tmp_path / "out"), "--box", "inset", "1:60,300,200,400", "1:60,300,200,400",
                   "--explain", str(why)]) == 0
    out = capsys.readouterr().out
    assert "box" in out and "inset" in out
    assert (tmp_path / "out" / "visdiff.pdf").exists()


def test_version_names_poppler_and_pillow(capsys):
    assert v.main(["--version"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"visdiff {v.VERSION}") and "poppler" in out and "Pillow" in out


# ---------------------------------------------------------------------------------------------
# the report: running heads, words that only moved, the explanation, the PDF


def test_running_heads_are_left_out_so_text_pushed_onto_the_next_page_is_no_change(tmp_path):
    """Fails without the running-head rule: the head words land at other places of the reading
    order when the text flow changes."""
    body = words(0, 600)        # 100 lines

    def doc(s1, s2):
        head = [(200, 20, 9, "Journal of Tests  Vol. 1")]
        return [{"text": head + column(50, 80, body[:s1])}, {"text": head + column(50, 80, body[s1:s2])},
                {"text": head + column(50, 80, body[s2:])}]
    res = compare(tmp_path, *pair(tmp_path, doc(45, 90), doc(38, 80)))
    assert res.changes == []
    assert res.counts["running heads"] == 6


def test_a_head_on_fewer_pages_than_the_rule_is_compared(tmp_path):
    def doc(head):
        return [{"text": [(200, 20, 9, head)] + column(50, 80, TEXT)}, {"text": column(50, 80, words(500, 60))},
                {"text": column(50, 80, words(600, 60))}]
    res = compare(tmp_path, *pair(tmp_path, doc("Draft one"), doc("Draft two")))
    assert res.counts["running heads"] == 0
    assert [(v.text(res.a, c.a), v.text(res.b, c.b)) for c in res.changes] == [("one", "two")]


def test_a_paragraph_moved_past_a_table_with_a_new_word_is_moved_words_and_one_edit(tmp_path):
    """The table is longer, so the alignment keeps it and the paragraph comes out as removed in
    one place and added, with the new word, in another: no exact move. Fails without moved_parts."""
    para, table, rest = words(200, 18), words(400, 60), words(0, 30)
    before = {"text": column(50, 60, para + table + rest)}
    after = {"text": column(50, 60, table + [para[0] + " NEWWORD"] + para[1:] + rest)}
    res = compare(tmp_path, *pair(tmp_path, [before], [after]))
    assert sorted(c.kind for c in res.changes) == ["added", "removed"]
    ex = v.explain(res)
    verdicts = sorted(e.verdict for e in ex.values())
    assert verdicts == ["layout", "words"]
    edit = next(e for e in ex.values() if e.verdict == "words")
    assert "Added “NEWWORD”." in edit.sentences


def test_a_number_change_is_explained_as_one(tmp_path):
    after = list(TEXT)
    after[5] = after[5].replace("t031", "t931")
    res = compare(tmp_path, *pair(tmp_path, [page(TEXT)], [page(after)]))
    (ex,) = v.explain(res).values()
    assert ex.verdict == "words" and ex.sentences == ["A number changed: “t031” became “t931”."]


def test_several_changes_in_one_place_are_summed_up_in_one_line_and_not_repeated(tmp_path):
    """What changed is one line by kind: the page images already show the changes. Fails if the
    explanation lists or marks the text again (the right side must be the why, not the diff)."""
    after = list(TEXT)
    after[5] = after[5].replace("t031", "abc")
    after[6] = after[6].replace("t037", "t037 NEW").replace("t040 ", "")
    res = compare(tmp_path, *pair(tmp_path, [page(TEXT)], [page(after)]))
    (ex,) = v.explain(res).values()
    assert ex.verdict == "words"
    assert ex.sentences == ["3 changes: 1 replacement, 1 addition and 1 removal."]
    assert not hasattr(ex, "tokens")


def test_the_explanation_file_reads_ranges_lists_and_comments_and_refuses_what_it_cannot_place(tmp_path):
    f = tmp_path / "why.txt"
    f.write_text("# reasons\n\n1: The title follows claim 1.\n3-5, 8: Line numbers: 5, 10.\n")
    assert v.read_explanations(f) == {1: "The title follows claim 1.", 3: "Line numbers: 5, 10.",
                                      4: "Line numbers: 5, 10.", 5: "Line numbers: 5, 10.", 8: "Line numbers: 5, 10."}
    for bad in ("Title: no place number\n", "9-7: a range that runs backwards\n", "2: one\n1-3: two\n"):
        f.write_text(bad)
        with pytest.raises(v.Fail):
            v.read_explanations(f)


def test_the_why_from_the_author_goes_to_its_place(tmp_path):
    """The reason is the author's, not the tool's. Fails if --explain is not wired to the place."""
    after = list(TEXT)
    after[5] = after[5].replace("t031", "abc")
    res = compare(tmp_path, *pair(tmp_path, [page(TEXT)], [page(after)]))
    (ex,) = v.explain(res, {1: "Renamed to match the new term."}).values()
    assert ex.why == "Renamed to match the new term."


def test_explain_is_required_and_every_place_needs_a_line(tmp_path, capsys):
    """No report without a line for each place. Fails if a run without --explain, or with a file that
    misses a place, writes a report or does not end with status 2; or if the first run does not
    print the places that the file needs, one line each, with tabs between the fields."""
    after = list(TEXT)
    after[5] = after[5].replace("t031", "abc")
    after[18] = after[18].replace("t110", "xyz")
    a = write_pdf(tmp_path / "a.pdf", [page(TEXT)])
    b = write_pdf(tmp_path / "b.pdf", [page(after)])
    out = tmp_path / "out" / "r.pdf"
    assert v.main([str(a), str(b), "-o", str(out)]) == 2
    io = capsys.readouterr()
    assert "\nplace\tbefore page\tafter page\tchange\tbefore text\tafter text\n1\t1\t1\treplaced\tt031\tabc\n" in io.out
    assert "--explain FILE is required" in io.err and "(1, 2)" in io.err and "PLACE: unknown" in io.err
    assert not out.exists()
    why = tmp_path / "why.txt"
    why.write_text("1: Renamed.\n")
    assert v.main([str(a), str(b), "-o", str(out), "--explain", str(why)]) == 2
    assert "no line for place 2." in capsys.readouterr().err
    assert not out.exists()
    why.write_text("1: Renamed.\n2: Renamed too.\n")
    assert v.main([str(a), str(b), "-o", str(out), "--explain", str(why)]) == 1
    assert out.exists()


def test_identical_files_need_no_explanation(tmp_path):
    a = write_pdf(tmp_path / "a.pdf", [page(TEXT)])
    assert v.main([str(a), str(a), "-o", str(tmp_path / "out")]) == 0


def test_a_change_of_punctuation_only_is_called_that(tmp_path):
    after = list(TEXT)
    after[5] = after[5].replace("t031 t032", "t031-t032")
    res = compare(tmp_path, *pair(tmp_path, [page(TEXT)], [page(after)]))
    (ex,) = v.explain(res).values()
    assert ex.sentences == ["Spacing or punctuation only: “t031 t032” became “t031-t032”."]


def test_a_replaced_image_is_framed_where_it_differs(tmp_path):
    """The frame goes round the area that differs, not round the whole image. Fails if the frame is
    the box of the image (100 pt wide here), or misses the changed square."""
    a, b = Image.new("RGB", (200, 200), (210, 210, 210)), Image.new("RGB", (200, 200), (210, 210, 210))
    b.paste((200, 0, 0), (120, 40, 160, 80))       # a square in the top right quarter
    a.save(tmp_path / "a.png")
    b.save(tmp_path / "b.png")
    box = (1, (100.0, 400.0, 200.0, 500.0))         # page 2, 100 x 100 pt: 2 px of the image per pt
    c = v.Change("image", a_box=box, b_box=box, note="replaced", a_img=tmp_path / "a.png", b_img=tmp_path / "b.png")
    doc = v.Doc("x", tmp_path / "x.pdf", "", "", 2)
    res = v.Result(doc, doc, changes=[c], places=[v.Place([c])])
    (frame,) = [r for r, style, _ in v.marks(res, "b")[1] if style == "image"]
    x0, y0, x1, y1 = frame
    assert x0 <= 160 and x1 >= 180 and y0 <= 420 and y1 >= 440      # the square: 160-180 x 420-440 pt
    assert x1 - x0 < 40 and y1 - y0 < 40                            # not the whole image


def test_the_pdf_writer_keeps_every_pixel_of_the_256_colour_page(tmp_path):
    """Two pages with text and marks, written and read back with pdfimages. The image in the PDF
    must be the 256-colour page exactly, and the 256 colours must stay close to the page. Fails if
    a page is lost, has another size, or its rows are decoded wrong (predictor, palette, bits)."""
    from PIL import ImageDraw
    pages = []
    for k in range(2):
        im = Image.new("RGB", (900, 600), "white")
        d = ImageDraw.Draw(im)
        d.rectangle([40, 40, 400, 120], fill=(250, 215, 215), outline=(215, 45, 45), width=3)
        d.text((60, 60 + 200 * k), f"page {k + 1}: 토양 수분 ρ_k", fill=(20, 20, 20), font=v.font(40))
        d.line([(0, 599), (899, 0)], fill=(25, 150, 60), width=5)
        pages.append(im)
    pdf = tmp_path / "p.pdf"
    v.write_pdf(pages, pdf, "test")
    info = subprocess.run([v.need("pdfinfo"), str(pdf)], capture_output=True, text=True).stdout
    assert re.search(r"^Pages:\s+2$", info, re.M)
    assert f"{900 * 72 / v.PAGE_DPI:g} x {600 * 72 / v.PAGE_DPI:g} pts" in info
    subprocess.run([v.need("pdfimages"), "-png", str(pdf), str(tmp_path / "x")], check=True)
    back = sorted(tmp_path.glob("x-*.png"))
    assert len(back) == 2
    for im, f in zip(pages, back):
        q = v.quantize(im).convert("RGB")
        assert ImageChops.difference(Image.open(f).convert("RGB"), q).getbbox() is None
        # each page has fewer than 256 colours, so they all stay: mean error 0. The fast octree method
        # used 18 colours here and was off by 0.95 grey levels on average (measured 2026-11-25).
        assert sum(ImageChops.difference(q, im).convert("L").getdata()) / (im.width * im.height) < 0.1


def test_moved_text_needs_a_line_too_and_unknown_is_a_line(tmp_path, capsys):
    """Every place needs a line, also a place where the words only moved. "unknown" is a line, and
    the report says so. Fails if a place of moved text can go into the report without a line, or if
    "unknown" is refused or counted as a reason."""
    para, table, rest = words(200, 18), words(400, 60), words(0, 30)
    before = {"text": column(50, 60, para + table + rest)}
    after = {"text": column(50, 60, table + [para[0] + " NEWWORD"] + para[1:] + rest)}
    a, b = pair(tmp_path, [before], [after])
    ex = v.explain(compare(tmp_path, a, b))
    moved = next(n for n, e in ex.items() if e.verdict == "layout")
    edit = next(n for n, e in ex.items() if e.verdict == "words")
    assert ex[moved].change == "moved" and ex[moved].heading == "Same words, different position"
    why, out = tmp_path / "why.txt", tmp_path / "r.pdf"
    why.write_text(f"{edit}: A new word.\n")
    assert v.main([str(a), str(b), "-o", str(out), "--explain", str(why)]) == 2
    assert f"no line for place {moved}." in capsys.readouterr().err and not out.exists()
    why.write_text(f"{edit}: A new word.\n{moved}: Unknown.\n")
    assert v.main([str(a), str(b), "-o", str(out), "--explain", str(why)]) == 1
    assert "reasons: 1 given, 1 unknown" in capsys.readouterr().out and out.exists()


def test_the_list_is_printed_before_the_report_is_made(tmp_path, capsys, monkeypatch):
    """The agent gets the places first. Fails if the list waits until the report is written."""
    after = list(TEXT)
    after[5] = after[5].replace("t031", "abc")
    a, b = pair(tmp_path, [page(TEXT)], [page(after)])
    why = tmp_path / "why.txt"
    why.write_text("1: Renamed.\n")
    seen = {}

    def write(*args, **kw):
        seen["out"] = capsys.readouterr().out
        return None
    monkeypatch.setattr(v, "write", write)
    v.main([str(a), str(b), "-o", str(tmp_path / "r.pdf"), "--explain", str(why)])
    assert "1\t1\t1\treplaced\tt031\tabc" in seen["out"]


def test_the_heading_comes_from_the_tool_and_not_from_the_claim(tmp_path):
    """Fails if the reason changes the heading, the change or the texts of the list."""
    after = list(TEXT)
    after[5] = after[5].replace("t031", "abc")
    res = compare(tmp_path, *pair(tmp_path, [page(TEXT)], [page(after)]))
    (plain,) = v.explain(res).values()
    (claimed,) = v.explain(res, {1: "Sensor count corrected."}).values()
    assert (plain.heading, plain.change, plain.before, plain.after) == \
        (claimed.heading, claimed.change, claimed.before, claimed.after) == ("“t031” became “abc”", "replaced", "t031", "abc")


def test_the_overviews_show_every_page_of_a_place_that_crosses_a_page(tmp_path):
    """Fails if only the first page of each place gets an overview."""
    box = (0.0, 0.0, 10.0, 10.0)
    pl = v.Place([], regions={"a": [(0, box), (1, box)], "b": [(0, box), (1, box)]})
    doc = v.Doc("x", tmp_path / "x.pdf", "", "", 2)
    assert v.overview_pairs(v.Result(doc, doc, places=[pl])) == [(0, 0), (1, 1)]


def _image_change(tmp_path, b_draw):
    a = Image.new("RGB", (400, 200), "white")
    b = a.copy()
    b_draw(b)
    a.save(tmp_path / "a.png")
    b.save(tmp_path / "b.png")
    box = (0, (100.0, 400.0, 300.0, 500.0))         # 200 x 100 pt: 2 px of the image per pt
    c = v.Change("image", a_box=box, b_box=box, note="replaced", a_img=tmp_path / "a.png", b_img=tmp_path / "b.png")
    doc = v.Doc("x", tmp_path / "x.pdf", "", "", 1, sizes=[(595, 842)])
    return c, v.Result(doc, doc, changes=[c], places=[v.Place([c], number=1)])


def test_the_image_frame_takes_a_change_of_colour_that_grey_would_hide(tmp_path):
    """A yellow square on white differs by about 29 in grey and by 255 in blue. Fails if the
    difference is taken in grey: then the frame goes round the black square only."""
    def two_squares(b):
        b.paste((0, 0, 0), (40, 50, 70, 80))
        b.paste((255, 255, 0), (300, 100, 340, 140))
    c, res = _image_change(tmp_path, two_squares)
    x0, y0, x1, y1 = v.image_area(c)
    assert x0 <= 40 / 400 and x1 >= 340 / 400 and y0 <= 50 / 200 and y1 >= 140 / 200


def test_the_report_says_only_the_frame_differs_only_when_nothing_outside_it_differs(tmp_path):
    """A strong square and a faint shift of colour elsewhere. The frame goes round the strong
    square, so the report must not say that only the framed area differs. Fails if it does."""
    def strong_and_faint(b):
        b.paste((0, 0, 0), (40, 50, 70, 80))
        b.paste((240, 240, 255), (300, 100, 380, 180))  # 15 in red and green: under the threshold
    c, res = _image_change(tmp_path, strong_and_faint)
    text = " ".join(v.explain(res, {1: "unknown"})[1].sentences)
    assert "Only the framed area" not in text and "outside the frame" in text.lower()

    def strong_only(b):
        b.paste((0, 0, 0), (40, 50, 70, 80))
    c, res = _image_change(tmp_path, strong_only)
    assert "Only the framed area of the image differs." in v.explain(res, {1: "unknown"})[1].sentences


def _long_table(tmp_path):
    rows = [(50, 80, 10, "Table 1: Temperature measured in degrees Celsius."),
            (50, 110, 10, "Position January February March")]
    rows += [(50, 130 + k * 14, 10, f"Row{k + 1}  {100 + k:.1f}  {200 + k:.1f}  {300 + k:.1f}") for k in range(20)]
    after = [(x, y, s, t.replace("210.0", "999.0")) for x, y, s, t in rows]
    return compare(tmp_path, *pair(tmp_path, [{"text": rows}], [{"text": after}]))


def test_a_changed_row_deep_in_a_long_table_still_shows_the_caption_and_the_headings(tmp_path):
    """Row 11 of 20 changed. Its crop cannot reach the top of the table, so the caption and the
    column headings come as a separate crop. Fails without that crop, or if it is the whole table."""
    res = _long_table(tmp_path)
    (pl,) = res.places
    for side, doc in (("a", res.a), ("b", res.b)):
        boxes = [r for _, r in pl.regions[side]] + [r for _, _, r in pl.context.get(side, [])]
        shown = {w.text for w in doc.words for r in boxes
                 if r[0] <= w.box[0] and w.box[2] <= r[2] and r[1] <= w.box[1] and w.box[3] <= r[3]}
        assert {"Table", "January", "March", "Row11"} <= shown
        assert "Row2" not in shown                  # the rows between are left out


def _passage(tmp_path, n):
    before = column(50, 100, words(0, n * 6), size=10, lead=12)
    after = column(50, 100, [s.replace("t", "x") for s in words(0, n * 6)], size=10, lead=12)
    a, b = pair(tmp_path, [{"text": before}], [{"text": after}])
    return compare(tmp_path, a, b)


def _blank_row(im, y):
    """No ink on the row: no pixel darker than the ink limit (text and mark lines are darker)."""
    return min(im.convert("L").crop((0, y, im.width, y + 1)).getdata()) >= v.INK


def test_a_place_taller_than_a_page_breaks_between_lines_and_repeats_its_heading(tmp_path, monkeypatch):
    """55 replaced lines do not fit on one page. Every page break must fall between two lines, and
    every page of the place must have the link back to the summary. Fails with a cut at a fixed
    height (the cut goes through a line here) or without the link on the next pages."""
    res = _passage(tmp_path, 55)
    pieces = []
    put = v.Book.put
    def record(book, im, rule=True):
        at = put(book, im, rule)
        pieces.append((at[0], im))
        return at
    monkeypatch.setattr(v.Book, "put", record)
    book = v.Book("test")
    book.y = v.PAGE_H
    exps = v.explain(res, {1: "unknown"})
    work = tmp_path / "work"
    pages = {"a": v.Pages(res.a, {0}, work, "a"), "b": v.Pages(res.b, {0}, work, "b")}
    mk = {"a": v.marks(res, "a"), "b": v.marks(res, "b")}
    v.place_block(book, res.places[0], res, exps[1], v.place_image(res.places[0], res, pages, mk))
    assert len(pieces) >= 2
    for _, im in pieces[:-1]:
        assert _blank_row(im, im.height - 1)
    back = {page for page, _, target in book.links if target == 0}
    assert {page for page, _ in pieces} <= back


def test_a_place_a_little_taller_than_a_page_is_not_made_smaller_than_10_pt(tmp_path, monkeypatch):
    """50 replaced lines are a little taller than a page. The words must stay at MIN_WORD_PX or
    more: the place goes onto a second page instead. Fails if the block is shrunk to fit."""
    res = _passage(tmp_path, 50)
    scales = []
    fit = v._fit
    monkeypatch.setattr(v, "_fit", lambda im, s: (scales.append(s), fit(im, s))[1])
    exps = v.explain(res, {1: "unknown"})
    work = tmp_path / "work"
    pages = {"a": v.Pages(res.a, {0}, work, "a"), "b": v.Pages(res.b, {0}, work, "b")}
    mk = {"a": v.marks(res, "a"), "b": v.marks(res, "b")}
    book = v.Book("test")
    v.place_block(book, res.places[0], res, exps[1], v.place_image(res.places[0], res, pages, mk))
    assert scales and min(scales) * v.WORD_PX >= v.MIN_WORD_PX * 0.999


def _table(top=80, n=20, caption="Table 1: Temperature measured in degrees Celsius.",
           header="Position January February March"):
    rows = [(50, top, 10, caption), (50, top + 30, 10, header)]
    return rows + [(50, top + 50 + k * 14, 10, f"Position{k + 1}  {100 + k:.1f}  {200 + k:.1f}  {300 + k:.1f}")
                   for k in range(n)]


def _shown(res, pl, side):
    doc = res.a if side == "a" else res.b
    boxes = [r for _, r in pl.regions[side]] + [r for _, _, r in pl.context.get(side, [])]
    return {w.text for w in doc.words for r in boxes
            if r[0] <= w.box[0] and w.box[2] <= r[2] and r[1] <= w.box[1] and w.box[3] <= r[3]}


def test_column_headings_with_numbers_are_still_headings(tmp_path):
    """The headings are years. They have numbers, like the rows of data, but they are the first
    row of the table under its caption. Fails if they are taken for a row of data and left out."""
    rows = _table(header="Position 2024 2025 2026")
    after = [(x, y, s, t.replace("210.0", "999.0")) for x, y, s, t in rows]
    res = compare(tmp_path, *pair(tmp_path, [{"text": rows}], [{"text": after}]))
    (pl,) = res.places
    for side in "ab":
        assert {"Table", "2024", "2025", "2026"} <= _shown(res, pl, side)


def test_the_caption_of_the_next_table_is_not_shown_with_this_table(tmp_path):
    """Two long tables, one under the other; a row of the first one changed. The caption of the
    second table introduces the rows under it. Fails if it is shown as context of the first table."""
    rows = _table(top=60, n=18, caption="Table 1: Motor temperature in degrees Celsius.")
    rows += _table(top=365, n=18, caption="Table 2: Fuel pressure in kilopascals.", header="Position Minimum Mean Maximum")
    after = [(x, y, s, t.replace("210.0", "999.0") if y < 365 else t) for x, y, s, t in rows]
    res = compare(tmp_path, *pair(tmp_path, [{"text": rows}], [{"text": after}]))
    (pl,) = res.places
    for side in "ab":
        shown = _shown(res, pl, side)
        assert {"Motor", "January"} <= shown and "Fuel" not in shown


def test_a_small_difference_outside_the_frame_is_reported_with_its_size(tmp_path):
    """A grey area changed by 8 of 255, outside the frame of a yellow square. The report must not
    say that only the framed area differs. Fails if differences of 8 or less are ignored."""
    def yellow_and_grey(b):
        b.paste((255, 255, 0), (50, 50, 80, 80))
        b.paste((247, 247, 247), (300, 30, 390, 190))
    c, res = _image_change(tmp_path, yellow_and_grey)
    text = " ".join(v.explain(res, {1: "unknown"})[1].sentences)
    assert "Only the framed area" not in text and "up to 8 of 255" in text


def test_lines_at_other_heights_on_the_two_sides_break_between_lines_on_each_side(tmp_path, monkeypatch):
    """The after lines are 6 pt lower than the before lines, so no pixel row is free on both sides.
    Each side must break between two of its own lines. Fails with one break row for both sides."""
    def side(prefix, shift):
        return [(35, 95 + k * 12 + (shift if k else 0), 10, " ".join(f"{prefix}{i:03d}" for i in range(k * 4, k * 4 + 4)))
                for k in range(55)]
    a, b = pair(tmp_path, [{"text": side("gypsy", 0)}], [{"text": side("jumpy", 6)}])
    res = compare(tmp_path, a, b)
    pieces = []
    put = v.Book.put
    monkeypatch.setattr(v.Book, "put", lambda book, im, rule=True: (pieces.append(im), put(book, im, rule))[1])
    book = v.Book("test")
    work = tmp_path / "work"
    pages = {"a": v.Pages(res.a, {0}, work, "a"), "b": v.Pages(res.b, {0}, work, "b")}
    mk = {"a": v.marks(res, "a"), "b": v.marks(res, "b")}
    pl = res.places[0]
    v.place_block(book, pl, res, v.explain(res, {pl.number: "unknown"})[pl.number], v.place_image(pl, res, pages, mk))
    assert len(pieces) >= 3
    for im in pieces[:-1]:
        assert _blank_row(im, im.height - 1)


def test_a_caption_with_numbers_and_headings_in_two_rows_are_kept(tmp_path):
    """The caption has two numbers ("25 and 50 percent"), and the years are in a second heading
    row under "Measurement year". Fails if the caption is taken for a row of data, or if the
    second heading row is left out."""
    rows = [(50, 85, 10, "Table 1: Temperature measured at 25 and 50 percent load."),
            (50, 113, 10, "Position              Measurement year"),
            (50, 127, 10, "                         2024 2025 2026")]
    rows += [(50, 145 + k * 14, 10, f"Position{k + 1}  {100 + k:.1f}  {200 + k:.1f}  {300 + k:.1f}") for k in range(22)]
    after = [(x, y, s, t.replace("212.0", "999.0")) for x, y, s, t in rows]
    res = compare(tmp_path, *pair(tmp_path, [{"text": rows}], [{"text": after}]))
    (pl,) = res.places
    for side in "ab":
        shown = _shown(res, pl, side)
        assert {"25", "50", "percent", "Measurement", "2024", "2026", "999.0" if side == "b" else "212.0"} <= shown
        assert "Position6" not in shown              # the rows between are left out


def test_the_caption_of_the_next_table_is_left_out_also_after_a_wider_gap(tmp_path):
    """As above, but the second table starts 20 pt lower, so its caption is past the usual row gap.
    Fails if the wider-gap path for captions takes it without the next-table check."""
    rows = _table(top=60, n=18, caption="Table 1: Motor temperature in degrees Celsius.")
    rows += _table(top=385, n=18, caption="Table 2: Fuel pressure in kilopascals.", header="Position Minimum Mean Maximum")
    after = [(x, y, s, t.replace("210.0", "999.0") if y < 385 else t) for x, y, s, t in rows]
    res = compare(tmp_path, *pair(tmp_path, [{"text": rows}], [{"text": after}]))
    (pl,) = res.places
    for side in "ab":
        shown = _shown(res, pl, side)
        assert {"Motor", "January"} <= shown and "Fuel" not in shown


def test_a_short_table_with_its_caption_far_from_the_change_is_one_crop(tmp_path):
    """The caption (with numbers) is more than 5 word heights above the changed row, but no row of
    data is left out between them. The crop must take the caption in one piece, with no strip that
    says rows are not shown. Fails if the caption is left out, or comes as a separate crop."""
    rows = [(50, 85, 10, "Table 1: Temperature at 25 and 50 percent load."),
            (50, 113, 10, "Position January February March")]
    rows += [(50, 131 + k * 14, 10, f"Position{k + 1}  {100 + k:.1f}  {200 + k:.1f}  {300 + k:.1f}") for k in range(4)]
    after = [(x, y, s, t.replace("203.0", "999.0")) for x, y, s, t in rows]
    res = compare(tmp_path, *pair(tmp_path, [{"text": rows}], [{"text": after}]))
    (pl,) = res.places
    for side in "ab":
        assert {"25", "percent", "January"} <= _shown(res, pl, side)
        assert not pl.context.get(side)


def _wide_table(note=None):
    """A table alone on its page, with wide columns, the caption under it and maybe a note."""
    cells = [("Position", "January", "February", "March")]
    cells += [(f"Position {k + 1}", f"{100 + k:.1f}", f"{200 + k:.1f}", f"{300 + k:.1f}") for k in range(22)]
    rows = [(x, 85 + (0 if r == 0 else 20 + (r - 1) * 14), 10, t)
            for r, row in enumerate(cells) for x, t in zip((60, 240, 350, 460), row)]
    rows.append((60, 85 + 20 + 22 * 14 + 10, 10, "Table 1: Motor temperature in degrees Celsius."))
    if note:
        rows.append((60, 85 + 20 + 22 * 14 + 28, 10, note))
    return rows


def test_a_table_alone_on_its_page_with_wide_columns_is_not_read_as_text_columns(tmp_path):
    """The gaps between the columns of the table look like the gaps between columns of text. Fails
    if they are taken for text columns: then the crop has only the column of the changed number."""
    rows = _wide_table()
    after = [(x, y, s, t.replace("212.0", "999.0")) for x, y, s, t in rows]
    res = compare(tmp_path, *pair(tmp_path, [{"text": rows}], [{"text": after}]))
    (pl,) = res.places
    for side in "ab":
        assert {"Position", "13", "112.0", "312.0"} <= _shown(res, pl, side)


def test_a_note_with_numbers_under_the_caption_does_not_hide_the_caption(tmp_path):
    """A note under the caption has two numbers ("25 runs at 50 percent"). Fails if it is taken for
    a row of a next table, so that the caption is left out as the caption of that table."""
    rows = [(50, 85, 10, "Position January February March")]
    rows += [(50, 105 + k * 14, 10, f"Position{k + 1}  {100 + k:.1f}  {200 + k:.1f}  {300 + k:.1f}") for k in range(22)]
    rows += [(50, 431, 10, "Table 1: Motor temperature in degrees Celsius."),
             (50, 449, 10, "Note: Values are means of 25 runs at 50 percent load.")]
    after = [(x, y, s, t.replace("212.0", "999.0")) for x, y, s, t in rows]
    res = compare(tmp_path, *pair(tmp_path, [{"text": rows}], [{"text": after}]))
    (pl,) = res.places
    for side in "ab":
        assert {"Motor", "Celsius."} <= _shown(res, pl, side)


def test_a_caption_in_two_lines_counts_as_the_caption_and_not_as_a_heading_row(tmp_path):
    """The caption takes two lines, and the headings take two more. Fails if the second caption
    line is counted as a row of the table, so that the second heading row (the years) is left out."""
    rows = [(50, 85, 10, "Table 1: Temperature measured at 25 and 50 percent load"),
            (50, 99, 10, "during the repeated bench tests, in degrees Celsius."),
            (50, 117, 10, "Position              Measurement year"),
            (50, 131, 10, "                         2024 2025 2026")]
    rows += [(50, 149 + k * 14, 10, f"Position{k + 1}  {100 + k:.1f}  {200 + k:.1f}  {300 + k:.1f}") for k in range(22)]
    after = [(x, y, s, t.replace("212.0", "999.0")) for x, y, s, t in rows]
    res = compare(tmp_path, *pair(tmp_path, [{"text": rows}], [{"text": after}]))
    (pl,) = res.places
    for side in "ab":
        assert {"bench", "Measurement", "2024", "2026"} <= _shown(res, pl, side)


def test_a_caption_in_two_lines_under_the_table_is_shown_whole(tmp_path):
    """The caption under the table takes two lines; the units are on the second. Fails if the crop
    stops after the first line of the caption."""
    rows = [(50, 85, 10, "Position January February March")]
    rows += [(50, 105 + k * 14, 10, f"Position{k + 1}  {100 + k:.1f}  {200 + k:.1f}  {300 + k:.1f}") for k in range(22)]
    rows += [(50, 431, 10, "Table 1: Motor temperature measured at 25 and 50 percent load"),
             (50, 445, 10, "during the repeated bench tests, in degrees Celsius.")]
    after = [(x, y, s, t.replace("212.0", "999.0")) for x, y, s, t in rows]
    res = compare(tmp_path, *pair(tmp_path, [{"text": rows}], [{"text": after}]))
    (pl,) = res.places
    for side in "ab":
        assert {"Motor", "bench", "Celsius."} <= _shown(res, pl, side)


def _column_page(width, edit=False):
    """Two columns of running text, set to width pt. The left column has a long table under its
    text. The words have different lengths and fill each line, as in a real page; a smaller width
    makes the text flow onto more lines."""
    def prose(x, top, n0, n):
        ws = [f"w{k:03d}" + "e" * (k * 7 % 6) for k in range(n0, n0 + n)]
        lines, cur = [], []
        for w in ws:                               # Helvetica 10 pt: about 5.6 pt for each character
            if cur and 5.6 * len(" ".join(cur + [w])) > width:
                lines.append(" ".join(cur))
                cur = []
            cur.append(w)
        lines.append(" ".join(cur))
        return [(x, top + 14 * k, 10, t) for k, t in enumerate(lines)]
    left = prose(50, 105, 0, 56)
    y = left[-1][1] + 34
    table = [(50, y, 10, "Table 1: Temperature in degrees Celsius."), (50, y + 22, 10, "Location"),
             (163, y + 22, 10, "2024"), (247, y + 22, 10, "2025")]
    for k in range(24):
        table += [(50, y + 44 + 14 * k, 10, f"Part{k:02d}"), (163, y + 44 + 14 * k, 10, str(100 + k)),
                  (247, y + 44 + 14 * k, 10, str(999 if edit and k == 12 else 200 + k))]
    return [{"text": left + table + prose(310, 105, 100, 300)}]


def test_text_that_flows_onto_more_lines_beside_a_long_table_is_no_change(tmp_path):
    """Both columns are set narrower, so the text takes more lines, and one table value changes.
    The table has many short lines. Fails if they make the gap between the columns of text look like
    a gap inside a table: then the two columns are read as one, and the flow makes many changes."""
    res = compare(tmp_path, *pair(tmp_path, _column_page(235), _column_page(228)))
    assert res.changes == []
    res = compare(tmp_path, *pair(tmp_path, _column_page(235), _column_page(228, edit=True)))
    assert [(c.kind, v.text(res.a, c.a), v.text(res.b, c.b)) for c in res.changes] == [("replaced", "212", "999")]


def test_a_caption_in_two_lines_set_apart_from_the_headings_is_kept(tmp_path):
    """The caption takes two lines, and a paragraph gap separates it from the headings. Fails if the
    wider gap is allowed only for the first line of a caption, so that the caption is left out."""
    rows = [(50, 85, 10, "Table 1: Temperature measured at 25 and 50 percent load"),
            (50, 99, 10, "during the repeated bench tests, in degrees Celsius."),
            (50, 127, 10, "Position              Measurement year"),
            (50, 141, 10, "                         2024 2025 2026")]
    rows += [(50, 159 + k * 14, 10, f"Position{k + 1}  {100 + k:.1f}  {200 + k:.1f}  {300 + k:.1f}") for k in range(22)]
    after = [(x, y, s, t.replace("212.0", "999.0")) for x, y, s, t in rows]
    res = compare(tmp_path, *pair(tmp_path, [{"text": rows}], [{"text": after}]))
    (pl,) = res.places
    for side in "ab":
        assert {"Temperature", "percent", "bench", "Celsius.", "2024"} <= _shown(res, pl, side)


DATA = Path(__file__).resolve().parent / "data"


def test_text_that_flows_around_a_table_across_both_columns_gives_only_the_real_change(tmp_path):
    """tests/data/spanning-table-*.pdf: two columns of text, a table across both columns in the
    middle of the page, and more text under it. The after text is set 7 pt narrower, and one table
    value changed (212 became 999). The pair was made with reportlab in the fifth independent review.
    A table column is in the gap between the text columns, so its numbers cover the gap on one side
    only. Fails if numbers count for the column gaps: then the two sides are read in different orders
    and the flow makes many changes (35 at commit 91c2f19)."""
    res = compare(tmp_path, DATA / "spanning-table-before.pdf", DATA / "spanning-table-after.pdf")
    assert [(c.kind, v.text(res.a, c.a), v.text(res.b, c.b)) for c in res.changes] == [("replaced", "212", "999")]


def test_text_that_flows_beside_a_long_table_in_one_column_gives_only_the_real_change(tmp_path):
    """tests/data/column-table-*.pdf: two columns of text; the left one has a long table under its
    text. The after text is set 7 pt narrower, and one table value changed (212 became 999). The pair
    was made with reportlab in the fifth independent review. Fails if each side of a gap is measured
    only up to the next gap: a gap inside the table then hides the gap between the text columns
    (13 places at commit e477730)."""
    res = compare(tmp_path, DATA / "column-table-before.pdf", DATA / "column-table-after.pdf")
    assert [(c.kind, v.text(res.a, c.a), v.text(res.b, c.b)) for c in res.changes] == [("replaced", "212", "999")]


def test_a_table_across_both_columns_keeps_its_rows_whole(tmp_path):
    """The same pair as above. A table column is in the gap between the text columns. Fails if the
    rows of the table are cut at that gap: then the crop has only the column of the changed number,
    without the row label and the year headings."""
    res = compare(tmp_path, DATA / "spanning-table-before.pdf", DATA / "spanning-table-after.pdf")
    (pl,) = res.places
    for side in "ab":
        assert {"Supply", "2024", "2025", "Temperature"} <= _shown(res, pl, side)   # the row of 212


@pytest.mark.parametrize("name", ["numbered", "footnotes", "reference-end"])
def test_text_that_flows_in_common_two_column_layouts_is_no_change(tmp_path, name):
    """tests/data/NAME-*.pdf, made with reportlab in the sixth independent review: two columns of
    text, the after text set 10 pt narrower, no word changed. "numbered": a numbered list with a short
    last column. "footnotes": a footnote under the columns. "reference-end": a list of references that
    ends near the bottom of the first column. Fails if the gap between the columns is found on one
    side only (a short column), or if words at the same place on both pages are called moved."""
    res = compare(tmp_path, DATA / f"{name}-before.pdf", DATA / f"{name}-after.pdf")
    assert [(c.kind, v.text(res.a, c.a)[:40]) for c in res.changes] == []


def test_a_table_row_with_a_long_label_across_both_columns_keeps_its_label(tmp_path):
    """tests/data/long-table-labels-reflow-edit-*.pdf (seventh independent review): a table across both
    columns with labels of four words ("Central motor mounting plate"); the text is set narrower and
    212 became 999. Fails if the label is cut off the row, so the crop has only numbers."""
    res = compare(tmp_path, DATA / "long-table-labels-reflow-edit-before.pdf", DATA / "long-table-labels-reflow-edit-after.pdf")
    assert [(c.kind, v.text(res.a, c.a), v.text(res.b, c.b)) for c in res.changes] == [("replaced", "212", "999")]
    (pl,) = res.places
    for side in "ab":
        assert {"Central", "plate", "Baseline", "Revised", "Temperature"} <= _shown(res, pl, side)


def test_a_filled_missing_value_does_not_mark_the_unchanged_cell_beside_it(tmp_path):
    """tests/data/missing-table-value-edit-*.pdf: "Not measured" became "212" in a table row; the
    112 beside it did not change. Fails if the row counts as a table row on one side only, so that
    112 carries its column place on that side only and looks changed."""
    res = compare(tmp_path, DATA / "missing-table-value-edit-before.pdf", DATA / "missing-table-value-edit-after.pdf")
    assert [(c.kind, v.text(res.a, c.a), v.text(res.b, c.b)) for c in res.changes] == [("replaced", "Not measured", "212")]


@pytest.mark.parametrize("name, changes", [("categorical-table-reflow-unchanged", []),
                                           ("categorical-table-reflow-edit", [("replaced", "Accepted", "Rejected")])])
def test_a_table_of_words_across_both_columns_keeps_the_reading_order(tmp_path, name, changes):
    """tests/data/categorical-table-*.pdf: a table of words ("Checked", "Accepted") across both
    columns of text, and the text set 7 pt narrower. Fails if the words of the table make the gap
    between the text columns disappear on one side: then the text is read in another order."""
    res = compare(tmp_path, DATA / f"{name}-before.pdf", DATA / f"{name}-after.pdf")
    assert [(c.kind, v.text(res.a, c.a), v.text(res.b, c.b)) for c in res.changes] == changes


def test_a_filled_missing_value_shows_the_headings_on_both_sides(tmp_path):
    """The same pair: the changed cell has no number on the before side ("Not measured"). Fails if
    only the side with a number counts as a table, so the before crop has no caption or headings."""
    res = compare(tmp_path, DATA / "missing-table-value-edit-before.pdf", DATA / "missing-table-value-edit-after.pdf")
    (pl,) = res.places
    for side in "ab":
        assert {"Temperature", "Baseline", "Revised", "Supply"} <= _shown(res, pl, side)


def test_a_table_of_words_shows_its_caption_and_headings(tmp_path):
    """tests/data/categorical-table-reflow-edit-*.pdf: "Accepted" became "Rejected" in a table of
    words. Fails if only rows with numbers count as table rows: then the crop has no headings, and the
    reader cannot tell what was accepted."""
    res = compare(tmp_path, DATA / "categorical-table-reflow-edit-before.pdf", DATA / "categorical-table-reflow-edit-after.pdf")
    (pl,) = res.places
    for side in "ab":
        assert {"Table", "Supply"} <= _shown(res, pl, side)


def test_a_removed_table_row_shows_the_headings_on_both_sides(tmp_path):
    """A row of a long table is removed. The after side has no word of the change. Fails if each side
    decides alone whether the place is in a table: then the after crop has no caption or headings."""
    rows = _table(n=22)
    after = [r for r in rows if not r[3].startswith("Position12 ")]
    after = [(x, y - 14 if y > rows[2 + 11][1] else y, s, t) for x, y, s, t in after]
    res = compare(tmp_path, *pair(tmp_path, [{"text": rows}], [{"text": after}]))
    (pl,) = res.places
    for side in "ab":
        assert {"Temperature", "January"} <= _shown(res, pl, side)


@pytest.mark.parametrize("name", ["procedure-table-reflow-long-title-and-caption", "prose-table-reflow-unchanged"])
def test_sentences_that_wrap_otherwise_in_table_cells_are_no_change(tmp_path, name):
    """tests/data/NAME-*.pdf (eighth independent review): a table whose cells hold sentences, set
    narrower, so the sentences wrap at other words; no word changed. Fails if the table is read
    across the cells line by line: then the order of the words changes, and words look moved."""
    res = compare(tmp_path, DATA / f"{name}-before.pdf", DATA / f"{name}-after.pdf")
    assert [(c.kind, v.text(res.a, c.a)[:30]) for c in res.changes] == []


def test_a_table_with_a_label_and_one_number_in_each_row_shows_its_headings(tmp_path):
    """tests/data/two-cell-numeric-table-*.pdf: rows of a label and one number; 112 became 999.
    Fails if such rows are not table rows: then the crop has no caption and no heading."""
    res = compare(tmp_path, DATA / "two-cell-numeric-table-before.pdf", DATA / "two-cell-numeric-table-after.pdf")
    (pl,) = res.places
    for side in "ab":
        assert {"Supply", "Temperature", "(degrees", "Celsius)", "test."} <= _shown(res, pl, side)   # heading, caption


def test_the_crop_of_a_paragraph_has_whole_lines(tmp_path):
    """tests/data/single-column-short-final-line-*.pdf: 42 became 43 on a short last line of a
    paragraph. Fails if the crop is only as wide as the change: then the line above is cut, and the
    words that say what was measured ("coolant outlet") are not shown."""
    res = compare(tmp_path, DATA / "single-column-short-final-line-before.pdf", DATA / "single-column-short-final-line-after.pdf")
    (pl,) = res.places
    for side in "ab":
        assert {"coolant", "outlet", "42" if side == "a" else "43"} <= _shown(res, pl, side)


def test_an_edit_in_a_table_cell_shows_the_whole_table_row(tmp_path):
    """tests/data/procedure-table-edit-*.pdf (eighth independent review): a table of conditions and
    actions, sentences in each cell, set narrower; "Remove" became "Retain" in an action. Fails if
    the crop has only the edited cell: the condition beside it says when the action applies."""
    res = compare(tmp_path, DATA / "procedure-table-edit-before.pdf", DATA / "procedure-table-edit-after.pdf")
    assert [(c.kind, v.text(res.a, c.a), v.text(res.b, c.b)) for c in res.changes] == [("replaced", "Remove", "Retain")]
    (pl,) = res.places
    for side in "ab":
        assert {"housing", "damage", "protective", "Required", "action"} <= _shown(res, pl, side)


@pytest.mark.parametrize("name", ["long-prose-table-edit", "long-cells-bottom-caption"])
def test_long_table_cells_keep_complete_condition_action_and_headings(tmp_path, name):
    """Four-line cells must retain both complete sentences and their table heading."""
    res = compare(tmp_path, DATA / f"{name}-before.pdf", DATA / f"{name}-after.pdf")
    assert [(c.kind, v.text(res.a, c.a), v.text(res.b, c.b)) for c in res.changes] == [("replaced", "Remove", "Retain")]
    condition = ("The motor housing shows visible damage around the upper mounting plate. "
                 "The protective cover remains secure, but the inspection reveals a crack extending toward the cable entry.")
    action = ("the protective cover and inspect the internal components for further damage. "
              "Record the crack length and ask the workshop to inspect the mounting points before operation.")
    heading = "Table 1: Inspection and maintenance actions for mechanical components. Observed condition Required maintenance action"
    for side in "ab":
        expected = set((condition + " " + action + " " + heading).split()) | {"Remove" if side == "a" else "Retain"}
        assert expected <= _shown(res, res.places[0], side)


@pytest.mark.parametrize("name", ["long-prose-table-reflow", "long-cells-bottom-caption-reflow-control"])
def test_long_table_cells_reflow_without_a_reported_change(tmp_path, name):
    res = compare(tmp_path, DATA / f"{name}-before.pdf", DATA / f"{name}-after.pdf")
    assert res.changes == []


@pytest.mark.parametrize("name", ["wrapped-table-heading", "centered-wrapped-headings",
                                  "right-aligned-wrapped-headings", "wrapped-headings-bottom-caption"])
def test_wrapped_table_heading_retains_measurement_units_and_caption(tmp_path, name):
    res = compare(tmp_path, DATA / f"{name}-before.pdf", DATA / f"{name}-after.pdf")
    assert [(c.kind, v.text(res.a, c.a), v.text(res.b, c.b)) for c in res.changes] == [("replaced", "112", "999")]
    heading = "Table 1: Surface temperatures after the endurance test. Component Surface temperature at the end of the test (degrees Celsius)"
    for side in "ab":
        assert set(heading.split()) | {"Supply"} <= _shown(res, res.places[0], side)


def test_a_long_wrapped_heading_is_kept_as_one_block(tmp_path):
    heading = ["Surface temperature", "at the end of the test", "measured at the outer casing",
               "after the motor stops", "(degrees Celsius)"]
    lines = [(50, 96, 10, "Table 1: Temperatures after the endurance test."), (50, 124, 10, "Component")]
    lines += column(360, 124, heading)
    lines += [(x, 208 + k * 22, 10, text) for k in range(16)
              for x, text in [(50, f"Position {k}"), (360, str(100 + k))]]
    after = [(x, y, size, "999" if text == "112" else text) for x, y, size, text in lines]
    res = compare(tmp_path, *pair(tmp_path, [{"text": lines}], [{"text": after}]))
    for side in "ab":
        assert set(" ".join(heading).split()) <= _shown(res, res.places[0], side)


@pytest.mark.parametrize("following_table", [False, True])
def test_long_parallel_paragraphs_do_not_share_a_table_crop(tmp_path, following_table):
    left = ["The inlet hose shows a coolant leak", "near the lower mounting bracket.",
            "The connection remains secure after", "the technician finishes the inspection."]
    right = ["The outlet pressure remains stable", "during the final inspection period.",
             "The pump reaches its operating speed", "before the vehicle returns to service."]
    lines = [(50, 55, 16, "Vehicle inspection and maintenance observations")]
    for top in (100, 190, 280):
        lines += column(50, top, left) + column(310, top, right)
    if following_table:
        lines += [(50, 355, 10, "Table 2: Results from the subsequent vehicle inspection.")]
        lines += [(x, top, 10, text) for top in (380, 394, 408)
                  for x, text in [(50, "Position"), (310, "100"), (440, "200")]]
    after = [(x, y, size, text.replace("stable", "low") if y == 190 and x == 310 else text)
             for x, y, size, text in lines]
    res = compare(tmp_path, *pair(tmp_path, [{"text": lines}], [{"text": after}]))
    assert len(res.places) == 1
    for side in "ab":
        assert "hose" not in _shown(res, res.places[0], side)


@pytest.mark.parametrize("position, before, after, condition, action", [
    ("first", "Replace", "Retain",
     "The inlet hose shows a small coolant leak near the lower mounting bracket. "
     "The leak remains visible after the connection is tightened and the system is filled again.",
     "the damaged hose and inspect the adjacent seal before starting the motor. "
     "Record the replacement date and repeat the leak test with the housing cover in place."),
    ("last", "Check", "Inspect",
     "The outlet pressure falls below the specified limit during the final inspection. "
     "The inlet supply is stable, and no visible leak appears at either connection during the test.",
     "the filter for debris and confirm that the pump reaches its operating speed. "
     "Measure the pressure at both connections before returning the vehicle to normal service."),
])
def test_wrapped_caption_keeps_complete_paired_table_cells(tmp_path, position, before, after, condition, action):
    name = f"long-{position}-row-wrapped-caption"
    res = compare(tmp_path, DATA / f"{name}-before.pdf", DATA / f"{name}-after.pdf")
    assert [(c.kind, v.text(res.a, c.a), v.text(res.b, c.b)) for c in res.changes] == [("replaced", before, after)]
    heading = ("Observed condition Required maintenance action Table 1: Inspection and maintenance actions for "
               "mechanical components after the endurance test.")
    for side, changed in [("a", before), ("b", after)]:
        assert set((condition + " " + action + " " + heading).split()) | {changed} <= _shown(res, res.places[0], side)


def test_wrapped_caption_table_reflow_has_no_changes(tmp_path):
    res = compare(tmp_path, DATA / "long-wrapped-caption-reflow-before.pdf", DATA / "long-wrapped-caption-reflow-after.pdf")
    assert res.changes == []


@pytest.mark.parametrize("name", ["three-columns-centered-caption-above", "three-columns-centered-caption-below",
                                  "three-columns-right-caption-below"])
def test_three_column_table_keeps_complete_wrapped_headings(tmp_path, name):
    res = compare(tmp_path, DATA / f"{name}-before.pdf", DATA / f"{name}-after.pdf")
    assert [(c.kind, v.text(res.a, c.a), v.text(res.b, c.b)) for c in res.changes] == [("replaced", "112", "999")]
    heading = ("Table 1: Mean and maximum surface temperatures after the endurance test. "
               "Component Mean Maximum surface temperature (degrees Celsius) Supply")
    for side in "ab":
        assert set(heading.split()) <= _shown(res, res.places[0], side)


def test_caption_beside_a_short_text_column_preserves_reading_order(tmp_path):
    res = compare(tmp_path, DATA / "short-column-table-value-edit-before.pdf", DATA / "short-column-table-value-edit-after.pdf")
    assert [(c.kind, v.text(res.a, c.a), v.text(res.b, c.b)) for c in res.changes] == [("replaced", "204", "999")]
