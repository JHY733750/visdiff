"""Real conversion checks, plus deliberate dependency, output, and timeout failures."""
import hashlib
import os
import subprocess
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import visdiff as v
from pdfgen import write_pdf


def test_compact_word_table_keeps_caption_condition_and_complete_action(tmp_path):
    data = Path(__file__).parent / "data"
    result = v.compare(str(data / "compact-word-table-before.docx"),
                       str(data / "compact-word-table-after.docx"), tmp_path)
    assert [(c.kind, v.text(result.a, c.a), v.text(result.b, c.b)) for c in result.changes] == [
        ("replaced", "Remove", "Retain")]
    assert len(result.places) == 1
    place = result.places[0]
    for side, doc in (("a", result.a), ("b", result.b)):
        boxes = place.regions[side] + [(p, box) for p, _, box in place.context.get(side, [])]
        visible = " ".join(w.text for w in doc.words if any(w.page == p and box[0] <= w.box[0]
                           and box[1] <= w.box[1] and w.box[2] <= box[2] and w.box[3] <= box[3]
                           for p, box in boxes))
        assert "Table 1. Cooling system operating limits" in visible
        assert "냉각 장치 작동 기준" in visible
        assert "Housing temperature above 80 degrees Celsius" in visible
        assert "motor housing and replace the seal." in visible


def rich_text(path, text="Alpha beta gamma."):
    path.write_text(r"{\rtf1\ansi\deff0 {\fonttbl {\f0 Helvetica;}}\f0\fs24 " + text + r"\par}")
    return path


def postscript(path, text="Alpha beta gamma."):
    path.write_text("%!PS-Adobe-3.0\n%%BoundingBox: 0 0 400 200\n"
                    "/Helvetica findfont 18 scalefont setfont\n"
                    f"40 100 moveto ({text}) show\nshowpage\n%%EOF\n")
    return path


@pytest.fixture(scope="module")
def office_samples(tmp_path_factory):
    """Build all approved Office formats with the installed LibreOffice, without extra libraries."""
    folder = tmp_path_factory.mktemp("office-samples")
    text = rich_text(folder / "sample.rtf")
    slide = folder / "sample.fodp"
    slide.write_text('''<?xml version="1.0" encoding="UTF-8"?>
<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
 xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"
 office:mimetype="application/vnd.oasis.opendocument.presentation" office:version="1.2">
 <office:body><office:presentation><draw:page draw:name="Page">
 <draw:frame svg:x="2cm" svg:y="2cm" svg:width="20cm" svg:height="4cm">
 <draw:text-box><text:p>Alpha beta gamma.</text:p></draw:text-box>
 </draw:frame></draw:page></office:presentation></office:body></office:document>''')
    output = folder / "output"
    output.mkdir()
    samples = {".rtf": text}
    for suffix in ("docx", "doc", "odt", "pptx", "ppt", "odp"):
        source = text if suffix in {"docx", "doc", "odt"} else slide
        result = subprocess.run([v._office_program(), f"-env:UserInstallation={(folder / ('profile-' + suffix)).as_uri()}",
                                 "--headless", "--convert-to", suffix, "--outdir", str(output), str(source)],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        assert result.returncode == 0, result.stderr
        target = output / f"sample.{suffix}"
        assert target.is_file(), result.stdout + result.stderr
        samples["." + suffix] = target
    return samples


@pytest.mark.parametrize("suffix", sorted(v.OFFICE_FORMATS | v.POSTSCRIPT_FORMATS))
def test_every_approved_format_renders_real_text_and_keeps_source_provenance(tmp_path, request, suffix):
    source = (postscript(tmp_path / f"sample{suffix}") if suffix in v.POSTSCRIPT_FORMATS
              else request.getfixturevalue("office_samples")[suffix])
    original = source.read_bytes()
    stamp = 1600000000
    os.utime(source, (stamp, stamp))
    work = tmp_path / "work"
    work.mkdir()
    doc = v.prepare(str(source), work)
    actual = subprocess.check_output([v.need("pdftotext"), str(doc.path), "-"], text=True)
    assert "Alpha beta gamma." in actual
    assert doc.name == str(source)
    assert doc.sha == hashlib.sha256(original).hexdigest()
    assert doc.pdf_sha == hashlib.sha256(doc.path.read_bytes()).hexdigest()
    assert doc.sha != doc.pdf_sha
    assert doc.time == time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp))
    assert suffix in doc.conversion and "Fonts and page layout can change" in doc.conversion
    assert ("LibreOffice" if suffix in v.OFFICE_FORMATS else "Ghostscript") in doc.conversion
    assert source.read_bytes() == original


def test_pdf_input_is_frozen_without_changing_its_provenance(tmp_path):
    source = write_pdf(tmp_path / "input.pdf", [{"text": [(30, 50, 12, "Alpha")]}])
    original = source.read_bytes()
    doc = v.prepare(str(source), tmp_path)
    source.write_bytes(b"a later build")
    assert doc.path.read_bytes() == original
    assert doc.sha == doc.pdf_sha == hashlib.sha256(original).hexdigest()
    assert doc.conversion == ""


def test_pdf_without_a_filename_extension_still_works(tmp_path):
    source = write_pdf(tmp_path / "input", [{"text": [(30, 50, 12, "Alpha")]}])
    doc = v.prepare(str(source), tmp_path)
    assert doc.sha == hashlib.sha256(source.read_bytes()).hexdigest()
    assert doc.conversion == ""


def test_same_basename_inputs_have_independent_conversion_outputs(tmp_path):
    before, after = tmp_path / "before with spaces", tmp_path / "after 한국어"
    before.mkdir()
    after.mkdir()
    a = rich_text(before / "same.rtf", "The value is 10.")
    b = rich_text(after / "same.rtf", "The value is 20.")
    work = tmp_path / "work"
    work.mkdir()
    result = v.compare(str(a), str(b), work)
    assert result.a.path != result.b.path
    assert [(c.kind, v.text(result.a, c.a), v.text(result.b, c.b)) for c in result.changes] == [
        ("replaced", "10.", "20.")]
    assert result.a.sha == hashlib.sha256(a.read_bytes()).hexdigest()
    assert result.b.sha == hashlib.sha256(b.read_bytes()).hexdigest()


def test_parallel_libreoffice_runs_use_independent_profiles(tmp_path):
    a = rich_text(tmp_path / "before.rtf", "Alpha before.")
    b = rich_text(tmp_path / "after.rtf", "Alpha after.")
    with ThreadPoolExecutor(max_workers=2) as pool:
        docs = list(pool.map(lambda path: v.prepare(str(path), tmp_path), (a, b)))
    texts = [subprocess.check_output([v.need("pdftotext"), str(doc.path), "-"], text=True) for doc in docs]
    assert "Alpha before." in texts[0]
    assert "Alpha after." in texts[1]
    assert docs[0].path.parent != docs[1].path.parent


def test_converted_input_at_a_git_revision_keeps_its_original_name_and_hash(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    source = rich_text(repo / "source.rtf", "Alpha at revision.")
    original = source.read_bytes()
    subprocess.run(["git", "-C", str(repo), "add", "source.rtf"], check=True)
    tree = subprocess.check_output(["git", "-C", str(repo), "write-tree"], text=True).strip()
    source.write_text("This is the current file.")
    monkeypatch.chdir(repo)
    doc = v.prepare(f"{tree}:source.rtf", tmp_path)
    assert doc.name == f"{tree}:source.rtf"
    assert doc.sha == hashlib.sha256(original).hexdigest()
    actual = subprocess.check_output([v.need("pdftotext"), str(doc.path), "-"], text=True)
    assert "Alpha at revision." in actual


@pytest.mark.parametrize("suffix", sorted(v.OFFICE_FORMATS | v.POSTSCRIPT_FORMATS))
def test_damaged_sources_fail_before_conversion(tmp_path, suffix):
    source = tmp_path / f"broken{suffix}"
    source.write_bytes(b"This is not the declared document format.")
    with pytest.raises(v.Fail, match="invalid or damaged"):
        v.prepare(str(source), tmp_path)


def test_damaged_zip_entry_fails_before_conversion(tmp_path):
    source = tmp_path / "broken.docx"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("unrelated.txt", "Not a Word document")
    with pytest.raises(v.Fail, match="invalid or damaged"):
        v.prepare(str(source), tmp_path)


@pytest.mark.parametrize("suffix", [".png", ".hwp", ".hwpx", ".txt"])
def test_excluded_formats_are_rejected(tmp_path, suffix):
    source = tmp_path / f"file{suffix}"
    source.write_bytes(b"unused")
    with pytest.raises(v.Fail, match="unsupported input format"):
        v.prepare(str(source), tmp_path)


@pytest.mark.parametrize("suffix, dependency", [(".rtf", "LibreOffice"), (".eps", "Ghostscript")])
def test_missing_converter_has_a_clear_error(tmp_path, monkeypatch, suffix, dependency):
    source = rich_text(tmp_path / "source.rtf") if suffix == ".rtf" else postscript(tmp_path / "source.eps")
    monkeypatch.setattr(v, "find", lambda name: None)
    if suffix == ".rtf":
        original_is_file = Path.is_file
        monkeypatch.setattr(Path, "is_file", lambda path: False if str(path).startswith("/Applications/") else original_is_file(path))
    with pytest.raises(v.Fail, match=dependency + " is required"):
        v.prepare(str(source), tmp_path)


def test_zero_exit_with_no_converted_pdf_is_an_error(tmp_path, monkeypatch):
    source = rich_text(tmp_path / "source.rtf")
    monkeypatch.setattr(v, "_convert_run", lambda *args: "LibreOffice test")
    with pytest.raises(v.Fail, match="conversion produced no PDF"):
        v.prepare(str(source), tmp_path)


def test_zero_exit_with_invalid_converted_pdf_is_an_error(tmp_path, monkeypatch):
    source = rich_text(tmp_path / "source.rtf")
    def damaged_output(cmd, *args):
        if "--outdir" in cmd:
            (Path(cmd[cmd.index("--outdir") + 1]) / "source.pdf").write_bytes(b"not a PDF")
        return "LibreOffice test"
    monkeypatch.setattr(v, "_convert_run", damaged_output)
    with pytest.raises(v.Fail, match="not a complete PDF"):
        v.prepare(str(source), tmp_path)


def test_nonzero_converter_exit_preserves_the_error():
    with pytest.raises(v.Fail, match="deliberate conversion failure"):
        v._convert_run([sys.executable, "-c", "import sys; sys.stderr.write('deliberate conversion failure'); sys.exit(3)"], "input")


def test_converter_timeout_stops_the_process():
    with pytest.raises(v.Fail, match="conversion timed out"):
        v._convert_run([sys.executable, "-c", "import time; time.sleep(10)"], "input", timeout=0.05)


def test_real_converter_rejects_invalid_postscript_program(tmp_path):
    source = tmp_path / "broken.ps"
    source.write_text("%!PS\nthis_name_does_not_exist_in_postscript\n")
    with pytest.raises(v.Fail, match="conversion failed"):
        v.prepare(str(source), tmp_path)


def test_real_libreoffice_rejects_damaged_word_package(tmp_path):
    source = tmp_path / "broken.docx"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("word/document.xml", "<broken")
    with pytest.raises(v.Fail, match="conversion produced no PDF|conversion failed"):
        v.prepare(str(source), tmp_path)


def test_real_libreoffice_rejects_truncated_rich_text(tmp_path):
    source = tmp_path / "broken.rtf"
    source.write_text(r"{\rtf1\ansi This was cut off")
    with pytest.raises(v.Fail, match="conversion produced no PDF|conversion failed"):
        v.prepare(str(source), tmp_path)
