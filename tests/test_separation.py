"""The tool runs from a copy of its folder in any other place, with python -I, and through the
visdiff wrapper: it needs nothing outside its own folder."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

from pdfgen import column, words, write_pdf

TOOL = Path(__file__).resolve().parents[1]


def _pair(tmp_path):
    lines = words(0, 60)
    a = write_pdf(tmp_path / "a.pdf", [{"text": column(50, 60, lines)}])
    lines[2] = lines[2].replace("t013", "NEW")
    b = write_pdf(tmp_path / "b.pdf", [{"text": column(50, 60, lines)}])
    why = tmp_path / "why.txt"                     # one change, so one place: --explain is required
    why.write_text("1: test reason\n")
    return a, b, why


def test_the_tool_runs_from_a_copy_outside_the_repository(tmp_path):
    copy = tmp_path / "copy"
    copy.mkdir()
    shutil.copy(TOOL / "visdiff.py", copy)
    a, b, why = _pair(tmp_path)
    r = subprocess.run([sys.executable, "-I", str(copy / "visdiff.py"), str(a), str(b), "-o", str(tmp_path / "out"),
                        "--explain", str(why)],
                       cwd=tmp_path, capture_output=True, text=True, env=dict(os.environ))
    assert r.returncode == 1, r.stderr
    assert "\treplaced\tt013\tNEW" in r.stdout


def test_the_tool_runs_with_the_path_of_a_process_that_an_editor_starts(tmp_path):
    """A process that an editor starts can have only the system folders on PATH. The tool
    must still find poppler. Fails if it looks for its programs on PATH only."""
    a, b, why = _pair(tmp_path)
    env = dict(os.environ, PATH="/usr/bin:/bin:/usr/sbin:/sbin")
    r = subprocess.run([sys.executable, str(TOOL / "visdiff.py"), str(a), str(b), "-o", str(tmp_path / "out"),
                        "--explain", str(why)],
                       cwd=tmp_path, capture_output=True, text=True, env=env)
    assert r.returncode == 1, r.stderr
    assert "\treplaced\tt013\tNEW" in r.stdout


def test_the_command_wrapper_runs_the_module(tmp_path):
    a, b, why = _pair(tmp_path)
    r = subprocess.run([str(TOOL / "visdiff"), str(a), str(b), "-o", str(tmp_path / "out"), "--explain", str(why)],
                       cwd=tmp_path, capture_output=True, text=True, env=dict(os.environ))
    assert r.returncode == 1, r.stderr
