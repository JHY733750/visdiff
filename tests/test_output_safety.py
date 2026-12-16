"""A report must preserve its inputs and unrelated files in the output folder."""
from pathlib import Path

import pytest

import visdiff as v
from pdfgen import write_pdf


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.mark.parametrize("alias", ["direct", "symlink", "hardlink", "folder"])
def test_output_cannot_replace_an_input(tmp_path, capsys, alias):
    before = tmp_path / "visdiff.pdf"
    before.write_bytes((EXAMPLES / "before.pdf").read_bytes())
    original = before.read_bytes()
    output = before
    if alias == "symlink":
        output = tmp_path / "alias.pdf"
        output.symlink_to(before)
    elif alias == "hardlink":
        output = tmp_path / "alias.pdf"
        output.hardlink_to(before)
    elif alias == "folder":
        output = tmp_path
    code = v.main([str(before), str(EXAMPLES / "after.pdf"), "--explain",
                   str(EXAMPLES / "why.txt"), "-o", str(output)])
    assert code == 2
    assert "would overwrite" in capsys.readouterr().err
    assert before.read_bytes() == original


def test_output_cannot_replace_the_reasons(tmp_path, capsys):
    reasons = tmp_path / "reasons.pdf"
    reasons.write_text("1-7: unknown\n")
    original = reasons.read_bytes()
    assert v.main([str(EXAMPLES / "before.pdf"), str(EXAMPLES / "after.pdf"),
                   "--explain", str(reasons), "-o", str(reasons)]) == 2
    assert "would overwrite" in capsys.readouterr().err
    assert reasons.read_bytes() == original


def test_report_preserves_unrelated_files_and_old_partial_name(tmp_path):
    sentinels = [tmp_path / name for name in
                 ("overview-1.png", "place-1.png", "changes.txt", "visdiff.pdf.part")]
    for path in sentinels:
        path.write_bytes(b"unrelated content")
    assert v.main([str(EXAMPLES / "before.pdf"), str(EXAMPLES / "after.pdf"),
                   "--explain", str(EXAMPLES / "why.txt"), "-o", str(tmp_path)]) == 1
    assert all(path.read_bytes() == b"unrelated content" for path in sentinels)
    assert (tmp_path / "visdiff.pdf").read_bytes().startswith(b"%PDF")


@pytest.mark.parametrize("kind", ["missing", "invalid encoding"])
def test_unreadable_reasons_return_a_clear_error(tmp_path, capsys, kind):
    reasons = tmp_path / "reasons.txt"
    if kind == "invalid encoding":
        reasons.write_bytes(b"\xff")
    output = tmp_path / "report.pdf"
    assert v.main([str(EXAMPLES / "before.pdf"), str(EXAMPLES / "after.pdf"),
                   "--explain", str(reasons), "-o", str(output)]) == 2
    assert "visdiff:" in capsys.readouterr().err
    assert not output.exists()


def test_default_reports_have_different_paths_in_the_same_second(tmp_path, monkeypatch, capsys):
    before = write_pdf(tmp_path / "before.pdf", [{"text": [(40, 50, 12, "Unchanged words")]}], producer="before")
    after = write_pdf(tmp_path / "after.pdf", [{"text": [(40, 50, 12, "Unchanged words")]}], producer="after")
    monkeypatch.setattr(v.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(v.time, "strftime", lambda *args: "fixed-time")
    paths = []
    for _ in range(2):
        assert v.main([str(before), str(after)]) == 0
        output = capsys.readouterr().out
        paths.append(Path(next(line.removeprefix("report: ") for line in output.splitlines()
                               if line.startswith("report: "))))
    assert paths[0] != paths[1]
    assert all(path.is_file() for path in paths)


@pytest.mark.parametrize("box", ["1:1..0,2,3,4", "1:30,20,10,40", "1:0,0,10000,10000"])
def test_invalid_manual_box_returns_an_error_without_a_report(tmp_path, capsys, box):
    output = tmp_path / "report.pdf"
    assert v.main([str(EXAMPLES / "before.pdf"), str(EXAMPLES / "after.pdf"),
                   "--box", "Inspection area", box, "1:0,0,10,10", "-o", str(output)]) == 2
    assert "--box" in capsys.readouterr().err
    assert not output.exists()
