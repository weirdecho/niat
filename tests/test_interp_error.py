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


def test_key_dict_yang_belum_ada_sama_dengan_hasil_build(tmp_path):
    kode = (
        'd = {"a": 1}\n'
        'jika d["b"] == ""\n    tampil "belum ada"\nselesai\n'
        'jika d["b"] != ""\n    tampil "SALAH"\nselesai\n'
        'd["c"] += 2\ntampil d["c"]\n'
        'd["e"] = d["e"] + 5\ntampil d["e"]\n'
    )
    r = jalankan(tmp_path, kode)
    assert r.returncode == 0, r.stdout + r.stderr
    exe = tmp_path / "a"
    subprocess.run([sys.executable, str(NIAT), "--build", str(tmp_path / "a.nt"), "-o", str(exe)],
                   capture_output=True, timeout=90)
    b = subprocess.run([str(exe)], capture_output=True, text=True, timeout=10)
    ri, bi = r.stdout.split(), b.stdout.split()
    assert ri[:2] == bi[:2] == ["belum", "ada"]
    assert [float(x) for x in ri[2:]] == [float(x) for x in bi[2:]] == [2.0, 5.0]


@pytest.mark.parametrize("kondisi,hasil", [
    ('a > 2 dan a < 3', ""),
    ('a > 2 atau a < 3', "ya"),
    ('bukan a > 2', ""),
    ('!(a < 2) && benar', "ya"),
    ('a != 5 || salah', ""),
])
def test_operator_logika(tmp_path, kondisi, hasil):
    r = jalankan(tmp_path, f'a = 5\njika {kondisi}\n    tampil "ya"\nselesai\n')
    assert r.returncode == 0, r.stdout
    assert r.stdout.strip() == hasil


def test_kata_dan_di_dalam_teks_tidak_diubah(tmp_path):
    r = jalankan(tmp_path, 'tampil "kamu dan aku ! atau dia"\n')
    assert r.stdout.strip() == "kamu dan aku ! atau dia"
