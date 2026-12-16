"""The report's visible words must remain searchable across page breaks."""
import re
import subprocess
import sys
from pathlib import Path

import visdiff as v

ROOT = Path(__file__).resolve().parents[1]


def test_searchable_korean_claim_and_continuation(tmp_path):
    report = tmp_path / "report.pdf"
    # Enough distinct words to force the claim across more than one report page.
    words = [f"proofword{i:04d}" for i in range(550)]
    claim = "한글 설명입니다.\n" + " ".join(words) + " 마지막 문장입니다."
    cmd = [sys.executable, str(ROOT / "visdiff.py"), str(ROOT / "examples/before.pdf"),
           str(ROOT / "examples/after.pdf"), "-o", str(report), "--note", "1", claim]
    for n in range(2, 8):
        cmd += ["--note", str(n), "unknown"]
    run = subprocess.run(cmd, capture_output=True, text=True)
    assert run.returncode == 1, run.stderr
    assert report.exists()
    result = subprocess.run([v.need("pdftotext"), "-layout", str(report), "-"],
                            check=True, capture_output=True, text=True).stdout
    assert "Document changes" in result
    assert "한글 설명입니다." in result
    assert "마지막 문장입니다." in result
    assert re.findall(r"proofword\d{4}", result) == words
    assert "Agent's claim" in result
    assert "Reason unknown" in result
    assert "Place 1, continued" in result
    assert "Back to the summary" in result
    assert result.count("\f") > 5
