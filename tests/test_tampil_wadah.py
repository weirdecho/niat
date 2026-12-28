import subprocess
import sys
from pathlib import Path

import pytest

NIAT = Path(__file__).resolve().parent.parent / "niat.py"


@pytest.mark.parametrize("kode", [
    'd = {"a": 1}\ntampil d\n',
    'L = [1, 2]\ntampil L\n',
    'd = {"a": 1}\ntampil "isi: {d}"\n',
    'L = [1, 2]\ntampil "isi: " + L\n',
])
def test_tampil_wadah_ditolak_dengan_e0014(tmp_path, kode):
    src = tmp_path / "a.nt"
    src.write_text(kode)
    r = subprocess.run(
        [sys.executable, str(NIAT), "--build", str(src), "-o", str(tmp_path / "a")],
        capture_output=True, text=True, timeout=60,
    )
    assert r.returncode != 0
    assert "E0014" in r.stdout + r.stderr
