"""Checks that an old explanation file cannot silently describe another comparison."""

import visdiff as v
from pdfgen import column, words, write_pdf


def test_unused_explanation_stops_report_creation(tmp_path, capsys):
    original = words(0, 120)
    revised = list(original)
    revised[5] = revised[5].replace("t031", "changed")
    before = write_pdf(tmp_path / "before.pdf", [{"text": column(50, 60, original)}])
    after = write_pdf(tmp_path / "after.pdf", [{"text": column(50, 60, revised)}])
    reasons = tmp_path / "reasons.txt"
    reasons.write_text("1: The term was corrected.\n2: A stale reason.\n", encoding="utf-8")
    output = tmp_path / "report.pdf"

    assert v.main([str(before), str(after), "--explain", str(reasons), "-o", str(output)]) == 2
    assert "no place 2" in capsys.readouterr().err
    assert not output.exists()
