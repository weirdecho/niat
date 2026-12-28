import subprocess
import sys
from pathlib import Path

import pytest

NIAT = Path(__file__).resolve().parent.parent / "niat.py"


def jalankan(tmp_path, kode):
    src = tmp_path / "a.nt"
    src.write_text(kode)
    return subprocess.run(
        [sys.executable, str(NIAT), str(src)],
        capture_output=True, text=True, timeout=30,
    )


@pytest.mark.parametrize("kode", [
    'tampil y + 1\n',
    'tampil 10 / 0\n',
    'x = [1, 2, 3]\ntampil x[5]\n',
    'd = {"a": 1}\ntampil d["zz"]\n',
    'tampil fungsigaada(3)\n',
])
def test_ekspresi_salah_jadi_error(tmp_path, kode):
    r = jalankan(tmp_path, kode)
    assert r.returncode == 1
    assert "[Niat Error] Baris" in r.stdout


def test_error_bisa_ditangkap(tmp_path):
    r = jalankan(tmp_path, 'coba\n    tampil 10 / 0\ntangkap\n    tampil "ketangkep"\nselesai\n')
    assert r.returncode == 0
    assert r.stdout.strip() == "ketangkep"


def test_builtin_khusus_build_diberi_tahu(tmp_path):
    r = jalankan(tmp_path, 'srv = http_listen(8080)\n')
    assert r.returncode == 1
    assert "pakai --build" in r.stdout
