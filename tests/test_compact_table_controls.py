"""Compact table controls for trailing cell text and nearby prose."""
from collections import Counter
from pathlib import Path
from zipfile import ZipFile

import pytest

import visdiff as v
from pdfgen import write_pdf


FOLLOWING_PROSE = ("Recorded results from the complete vehicle inspection include every pressure reading "
                   "and coolant connection.")


@pytest.mark.parametrize("caption_position", ["above", "below", "short"])
@pytest.mark.parametrize("edit", [True, False])
def test_caption_placement_does_not_turn_wrapping_into_word_moves(tmp_path, caption_position, edit):
    source = Path(__file__).parent / "data" / "compact-word-table-before.docx"
    caption = "Table 1. Cooling system operating limits / 냉각 장치 작동 기준"
    paths = []
    for side in ("before", "after"):
        path = tmp_path / f"{side}.docx"
        paths.append(path)
        with ZipFile(source) as original, ZipFile(path, "w") as output:
            for entry in original.infolist():
                data = original.read(entry)
                if entry.filename == "word/document.xml":
                    text = data.decode()
                    if caption_position == "below":
                        paragraph = f"<w:p><w:r><w:t>{caption}</w:t></w:r></w:p>"
                        assert paragraph in text
                        text = text.replace(paragraph, "").replace("</w:tbl>", "</w:tbl>" + paragraph)
                    elif caption_position == "short":
                        text = text.replace(caption, "Table 1. Operating limits")
                    if side == "after" and edit:
                        text = text.replace("Remove the motor", "Retain the motor")
                    size = 28 if side == "after" and not edit else 26
                    text = text.replace("<w:r>", '<w:r><w:rPr><w:rFonts w:ascii="Times New Roman" '
                                        f'w:hAnsi="Times New Roman"/><w:sz w:val="{size}"/></w:rPr>')
                    data = text.encode()
                output.writestr(entry, data)
    result = v.compare(str(paths[0]), str(paths[1]), tmp_path)
    expected = [("replaced", "Remove", "Retain")] if edit else []
    assert [(c.kind, v.text(result.a, c.a), v.text(result.b, c.b)) for c in result.changes] == expected
    assert len(result.places) == int(edit)


def document_pair(folder, long_cell):
    source = Path(__file__).parent / "data" / "compact-word-table-before.docx"
    condition = ("Normal operating temperature measured after the vehicle has completed the full inspection "
                 "and every coolant inlet has returned to the required operating pressure")
    action = ("Continue monitoring the cooling system until the supervisor has inspected every inlet hose "
              "and approved the operating pressure.")
    paths = []
    for side in ("before", "after"):
        path = folder / f"{side}.docx"
        paths.append(path)
        with ZipFile(source) as original, ZipFile(path, "w") as output:
            for entry in original.infolist():
                data = original.read(entry)
                if entry.filename == "word/document.xml":
                    text = data.decode()
                    if long_cell == "left":
                        text = text.replace("Normal operating temperature", condition)
                        text = text.replace("Continue monitoring the cooling system.", "Continue monitoring.")
                    else:
                        text = text.replace("Continue monitoring the cooling system.", action)
                    if side == "after":
                        text = text.replace("Continue monitoring", "Stop monitoring")
                    text = text.replace("</w:tbl>", f"</w:tbl><w:p><w:r><w:t>{FOLLOWING_PROSE}</w:t></w:r></w:p>")
                    text = text.replace("<w:r>", '<w:r><w:rPr><w:rFonts w:ascii="Times New Roman" '
                                        'w:hAnsi="Times New Roman"/><w:sz w:val="26"/></w:rPr>')
                    data = text.encode()
                output.writestr(entry, data)
    return paths, condition if long_cell == "left" else action


@pytest.mark.parametrize("long_cell", ["left", "right"])
def test_final_cell_continuations_remain_visible_and_following_prose_keeps_its_order(tmp_path, long_cell):
    paths, passage = document_pair(tmp_path, long_cell)
    result = v.compare(str(paths[0]), str(paths[1]), tmp_path)
    assert [(c.kind, v.text(result.a, c.a), v.text(result.b, c.b)) for c in result.changes] == [
        ("replaced", "Continue", "Stop")]
    assert len(result.places) == 1
    for side, doc in (("a", result.a), ("b", result.b)):
        place = result.places[0]
        boxes = place.regions[side] + [(p, box) for p, _, box in place.context.get(side, [])]
        visible = [word.text for word in doc.words if any(word.page == page and
                   box[0] <= word.box[0] and box[1] <= word.box[1] and
                   word.box[2] <= box[2] and word.box[3] <= box[3] for page, box in boxes)]
        expected = passage.replace("Continue", "Stop") if side == "b" else passage
        assert Counter(expected.split()) <= Counter(visible)
        first = next(index for index, unit in enumerate(doc.units) if unit.token == "Recorded")
        assert v.text(doc, range(first, len(doc.units))) == FOLLOWING_PROSE
        prose_rows = {doc.words[word].row for unit in doc.units[first:] for word in unit.words}
        assert prose_rows.isdisjoint(doc.cells)


def test_a_caption_confined_to_one_column_does_not_absorb_parallel_prose(tmp_path):
    lines = [(50, 50, 12, "Inspection procedure for the complete vehicle and cooling assembly"),
             (50, 75, 10, "Table 1. Local limits"),
             (330, 75, 10, "The technician checks the outer casing.")]
    for top, label, value, prose in (
            (90, "Position", "Value", "The inspection continues after cleaning."),
            (104, "Inlet", "80", "The recorded pressure remains stable."),
            (118, "Outlet", "90", "The vehicle can return to the workshop.")):
        lines += [(50, top, 10, label), (180, top, 10, value), (330, top, 10, prose)]
    before = write_pdf(tmp_path / "before.pdf", [{"text": lines}])
    revised = [(x, top, size, text.replace("stable", "low")) for x, top, size, text in lines]
    after = write_pdf(tmp_path / "after.pdf", [{"text": revised}])
    result = v.compare(str(before), str(after), tmp_path)
    assert [(c.kind, v.text(result.a, c.a), v.text(result.b, c.b)) for c in result.changes] == [
        ("replaced", "stable.", "low.")]
    for doc in (result.a, result.b):
        prose_rows = {word.row for word in doc.words if word.box[0] >= 330}
        assert prose_rows.isdisjoint(doc.cells)
