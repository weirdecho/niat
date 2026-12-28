import subprocess
import sys
from pathlib import Path

NIAT = Path(__file__).resolve().parent.parent / "niat.py"


def build(tmp_path, *flag):
    src = tmp_path / "a.nt"
    src.write_text('x = [1, 2, 3]\ni = 5\ntampil x[i]\n')
    exe = tmp_path / "a"
    b = subprocess.run([sys.executable, str(NIAT), "--build", str(src), "-o", str(exe), *flag],
                       capture_output=True, text=True, timeout=90)
    assert exe.exists(), b.stdout + b.stderr
    return subprocess.run([str(exe)], capture_output=True, text=True, timeout=10)


def test_index_di_luar_batas_berhenti_secara_default(tmp_path):
    r = build(tmp_path)
    assert r.returncode == 1
    assert "Index out of bounds" in r.stderr


def test_unsafe_mematikan_pengecekan(tmp_path):
    assert build(tmp_path, "--unsafe").returncode == 0
