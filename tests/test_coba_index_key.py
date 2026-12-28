import subprocess
import sys
from pathlib import Path

NIAT = Path(__file__).resolve().parent.parent / "niat.py"


def run_dan_build(tmp_path, kode):
    src = tmp_path / "a.nt"
    src.write_text(kode)
    r = subprocess.run([sys.executable, str(NIAT), str(src)], capture_output=True, text=True, timeout=30)
    exe = tmp_path / "a"
    b = subprocess.run([sys.executable, str(NIAT), "--build", str(src), "-o", str(exe)],
                       capture_output=True, text=True, timeout=90)
    assert exe.exists(), b.stdout + b.stderr
    n = subprocess.run([str(exe)], capture_output=True, text=True, timeout=10)
    return r, n


def test_coba_menangkap_index_di_luar_batas(tmp_path):
    kode = ('tugas ambil(i)\n    x = [1, 2]\n    kembali x[i]\nselesai\n'
            'coba\n    tampil ambil(9)\ntangkap\n    tampil "tangkap"\nselesai\n'
            'coba\n    y = [1]\n    y[5] = 2\ntangkap\n    tampil "lagi"\nselesai\n')
    r, n = run_dan_build(tmp_path, kode)
    assert r.stdout.split() == n.stdout.split() == ["tangkap", "lagi"], (r.stdout, n.stdout, n.stderr)


def test_key_gabungan_teks_dan_angka(tmp_path):
    kode = ('d = {}\ni = 0\nselama i < 3\n    d["k" + i] = d["k" + i] + i\n    i += 1\nselesai\n'
            'jika d["k" + 2] != ""\n    tampil "ada"\nselesai\n'
            'tampil "n=" + i\ntampil 2 + 3\n')
    r, n = run_dan_build(tmp_path, kode)
    assert r.returncode == 0, r.stdout
    assert r.stdout.split() == n.stdout.split() == ["ada", "n=3", "5"], (r.stdout, n.stdout)
