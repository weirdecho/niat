import subprocess
import sys
from pathlib import Path

import pytest

NIAT = Path(__file__).resolve().parent.parent / "niat.py"


def build_dan_jalankan(tmp_path, kode):
    src = tmp_path / "a.nt"
    src.write_text(kode)
    exe = tmp_path / "a"
    b = subprocess.run([sys.executable, str(NIAT), "--build", str(src), "-o", str(exe)],
                       capture_output=True, text=True, timeout=90)
    assert exe.exists(), b.stdout + b.stderr
    return subprocess.run([str(exe)], capture_output=True, text=True, timeout=10)


@pytest.mark.parametrize("kode", [
    'x = 0\ntampil 10 / x\n',
    'x = 0\ntampil 10 % x\n',
    'x = 0.0\ntampil 1.5 / x\n',
    'x = 0\ny = 8\ny /= x\ntampil y\n',
])
def test_bagi_nol_berhenti(tmp_path, kode):
    r = build_dan_jalankan(tmp_path, kode)
    assert r.returncode == 1
    assert "nol" in r.stderr


def test_bagi_nol_bisa_ditangkap(tmp_path):
    r = build_dan_jalankan(tmp_path, 'x = 0\ncoba\n    tampil 10 / x\ntangkap\n    tampil "ketangkep"\nselesai\n')
    assert r.returncode == 0
    assert r.stdout.strip() == "ketangkep"
