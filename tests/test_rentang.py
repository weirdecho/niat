import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROGRAM = """tugas total(n)
    t = 0
    untuk i dari 1 sampai n
        t += i
    selesai
    kembali t
selesai

a = 2
b = 6
untuk i dari a sampai b
    jika i == 3
        lanjut
    selesai
    jika i == 5
        berhenti
    selesai
    untuk j dari 1 sampai 2
        tampil "{i}-{j}"
    selesai
selesai
for k from 3 to 1
    tampil "tidak boleh muncul"
end
x = total(10)
tampil x
"""
HARAP = "2-1\n2-2\n4-1\n4-2\n55\n"


def jalan(cmd, cwd):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                       env=dict(os.environ, PYTHONPATH=ROOT))
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def test_rentang(tmp_path):
    f = tmp_path / "r.nt"
    f.write_text(PROGRAM, encoding="utf-8")
    niat = os.path.join(ROOT, "niat.py")
    assert jalan([sys.executable, niat, str(f)], tmp_path) == HARAP
    jalan([sys.executable, niat, "--build", str(f), "-o", str(tmp_path / "r")], tmp_path)
    assert jalan([str(tmp_path / "r")], tmp_path) == HARAP
    jalan([sys.executable, niat, "--wasm", str(f), "-o", str(tmp_path / "r.wasm")], tmp_path)


def test_rentang_tidak_bentrok_namespace(tmp_path):
    niat = os.path.join(ROOT, "niat.py")
    kasus = [
        ("r2_1", "niat_r2_1_n", 999),
        ("r1", "niat_r1_n", 999),
        ("ur2_1", "_niat_r2_1_n", 777),
        ("ur1", "_niat_r1_n", 777),
        ("ur2_1_a", "_niat_r2_1_akhir", 888),
        ("ur1_a", "_niat_r1_akhir", 888),
    ]
    for label, nama, nilai in kasus:
        src = f"{nama} = {nilai}\nuntuk i dari 1 sampai 3\n    tampil i\nselesai\ntampil {nama}\n"
        harap = f"1\n2\n3\n{nilai}\n"
        f = tmp_path / f"{label}.nt"
        f.write_text(src, encoding="utf-8")
        assert jalan([sys.executable, niat, str(f)], tmp_path) == harap, f"PY gagal: {label}"
        bin_p = tmp_path / label
        jalan([sys.executable, niat, "--build", str(f), "-o", str(bin_p)], tmp_path)
        assert jalan([str(bin_p)], tmp_path) == harap, f"C gagal: {label}"
