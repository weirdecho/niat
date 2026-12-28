"""Kepemilikan string native: aman (ASan/UBSan + LeakSanitizer) dan RSS datar."""
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from niat_ast.codegen_c import transpile_ast_to_c

pytestmark = pytest.mark.skipif(not shutil.which("gcc") or sys.platform != "linux",
                                reason="butuh gcc di Linux")

PROGRAM = '''
tugas salam(nama)
    nama = "Halo " + nama
    kembali nama
selesai

tugas pilih(n)
    a = "nilai " + "!"
    b = a
    jika n > 0
        kembali b
    selesai
    kembali "nol"
selesai

tugas cari_b(x)
    d = ["a", "b", "c"]
    untuk setiap w di d
        jika w == x
            kembali w
        selesai
    selesai
    kembali "tidak"
selesai

s = "literal"
s = s
t = s
s += s
s += "!"
tampil s, t
u = oper t
tampil u, s
xs = ["satu", "dua"]
tambah u ke xs
v = xs[0]
xs[0] = "diganti " + v
tampil v, xs[0]
kamus = {"k": "awal"}
v = kamus["k"]
kamus["k"] = kamus["k"] + " baru"
tampil v, kamus["k"]
angka = {}
angka[5] = 1
w = ""
untuk setiap w di xs
    w = w + "?"
    tampil w
selesai
tampil "[" + w + "]"
untuk setiap k di xs
    tambah k + k ke xs
    xs[0] = "x"
    tampil k
    jika panjang(xs) > 6
        berhenti
    selesai
selesai
i = 0
akum = ""
selama i < 40
    i += 1
    tampil "i=" + i
    akum = salam(akum + pilih(i))
    akum = gabung(pisah(akum, " "), "_")
    jika i % 2 == 0
        lanjut
    selesai
    tampil salam(salam("x")), pilih(0), cari_b("b"), cari_b("z")
selesai
ulangi 3 kali
    tampil angka[5], "n=" + 3.5
selesai
tampil akum
'''

# Server: dua jalur leak asli (p = http_path, concat langsung ke http_html)
SERVER = '''
srv = http_listen({port})
i = 1
selama i > 0
    cli = http_accept(srv)
    p = http_path(cli)
    q = p
    jika p == "/api"
        http_json(cli, "{{\\"path\\":\\"" + q + "\\"}}")
    selesai
    jika p != "/api"
        http_html(cli, "<h1>Halo dari Niat!</h1><p>Path: " + p + "</p><p>" + ganti(p, "/", "-") + "</p>")
    selesai
selesai
'''


def bangun(d, sumber, *flags):
    (d / "p.c").write_text(transpile_ast_to_c(sumber), encoding="utf-8")
    subprocess.run(["gcc", *flags, "p.c", "-o", "p", "-lm"], cwd=d, check=True, capture_output=True)
    return d / "p"


def asan_tersedia(d):
    (d / "a.c").write_text("int main(void){return 0;}")
    r = subprocess.run("gcc -fsanitize=address,undefined a.c -o a && ./a",
                       shell=True, cwd=d, capture_output=True)
    return r.returncode == 0


def test_asan_ubsan_tanpa_leak(tmp_path):
    if not asan_tersedia(tmp_path):
        pytest.skip("ASan/LeakSanitizer tidak bisa jalan di sini (mis. proot)")
    exe = bangun(tmp_path, PROGRAM, "-g", "-O1", "-fsanitize=address,undefined",
                 "-fno-sanitize-recover=all")
    r = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    baris = r.stdout.splitlines()
    assert baris[:3] == ["literalliteral! literal", "literal literalliteral!", "satu diganti satu"]
    assert baris[3] == "awal awal baru"


def test_param_concat_angka_paritas(tmp_path):
    kode = '''tugas pilih(n)
    kembali "nilai " + n
selesai
tugas kiri(n)
    kembali n + " nilai"
selesai
tugas flt(n)
    kembali "f:" + n
selesai
tugas campur(n)
    kembali "c:" + n
selesai
tampil pilih(1)
tampil kiri(2)
tampil flt(1.5)
tampil campur(3)
tampil campur("tiga")
'''
    src = tmp_path / "paritas_concat.nt"
    src.write_text(kode, encoding="utf-8")
    root = Path(__file__).resolve().parent.parent
    niat_py = root / "niat.py"
    ri = subprocess.run([sys.executable, str(niat_py), str(src)], capture_output=True, text=True, check=True)
    rb = subprocess.run(
        [sys.executable, "-m", "niat_ast", "--build", str(src)],
        cwd=tmp_path,
        env=dict(os.environ, PYTHONPATH=str(root)),
        capture_output=True,
        text=True,
    )
    assert rb.returncode == 0, rb.stdout + rb.stderr
    rr = subprocess.run([str(tmp_path / "paritas_concat")], capture_output=True, text=True, check=True)
    assert rr.stdout == ri.stdout
    assert rr.stdout.splitlines() == ["nilai 1", "2 nilai", "f:1.5", "c:3", "c:tiga"]


def test_foreach_mutasi_lewat_fungsi(tmp_path):
    kode = '''tugas ganti_nol(arr)
    arr[0] = "BARU"
selesai

xs = ["panjang_sekali_awal", "kedua"]
untuk setiap k di xs
    ganti_nol(xs)
    tampil k
selesai
tampil xs[0]
'''
    exe = bangun(tmp_path, kode, "-O1")
    r = subprocess.run([str(exe)], capture_output=True, text=True, check=True, timeout=30)
    assert r.stdout.splitlines() == ["panjang_sekali_awal", "kedua", "BARU"]


def test_foreach_mutasi_lewat_pinjam(tmp_path):
    kode = '''tugas ganti_nol(arr)
    arr[0] = "BARU"
selesai

xs = ["panjang_sekali_awal", "kedua"]
untuk setiap k di xs
    ganti_nol(hutang ubah xs)
    tampil k
selesai
tampil xs[0]
'''
    exe = bangun(tmp_path, kode, "-O1")
    r = subprocess.run([str(exe)], capture_output=True, text=True, check=True, timeout=30)
    assert r.stdout.splitlines() == ["panjang_sekali_awal", "kedua", "BARU"]


def rss_kb(pid):
    for baris in Path(f"/proc/{pid}/status").read_text().splitlines():
        if baris.startswith("VmRSS:"):
            return int(baris.split()[1])


def test_rss_server_datar(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    exe = bangun(tmp_path, SERVER.format(port=port), "-O2")
    srv = subprocess.Popen([str(exe)])
    try:
        c = None
        for _ in range(100):
            try:
                c = socket.create_connection(("127.0.0.1", port), 3)
                break
            except OSError:
                time.sleep(0.05)
        if c is None:
            raise RuntimeError(f"server gagal siap di port {port}")
        req = f"GET /{'x' * 500} HTTP/1.1\r\n\r\nGET /api HTTP/1.1\r\n\r\n".encode()

        def putaran(n):
            for _ in range(n):
                c.sendall(req)
                data = b""
                while not data.endswith(b'"}'):
                    data += c.recv(65536)

        ringan = os.environ.get("NIAT_LIGHT_TESTS") == "1"
        with c:
            putaran(100 if ringan else 2000)          # pemanasan
            awal = rss_kb(srv.pid)
            for _ in range(1 if ringan else 3):
                putaran(200 if ringan else 5000)      # bocor 500 byte/req akan menambah ~5 MB per putaran
                assert rss_kb(srv.pid) - awal < 512
    finally:
        srv.kill()
        srv.wait()


def test_longjmp_tidak_bocor_string(tmp_path):
    kode = '''tugas pecah(n)
    s = "halo-" + n + "-xxxxxxxxxxxxxxxxxxxxxxxx"
    t = s + "-salinan"
    x = angka("bukan_angka")
    kembali t + x
selesai

tugas jalankan(batas)
    i = 0
    gagal = 0
    selama i < batas
        i += 1
        coba
            pecah(i)
        tangkap
            gagal += 1
        selesai
    selesai
    kembali gagal
selesai

tampil jalankan({n})
'''
    def ukur_uordblks(n):
        c_src = transpile_ast_to_c(kode.format(n=n))
        c_src = '#include <malloc.h>\n' + c_src
        needle = '    niat_tmp_lepas(0);\n    return 0;'
        assert c_src.count(needle) == 1
        c_src = c_src.replace(
            needle,
            '    niat_tmp_lepas(0);\n    fprintf(stderr, "uord=%zu\\n", mallinfo2().uordblks);\n    return 0;',
            1,
        )
        d = tmp_path / f"n{n}"
        d.mkdir()
        (d / "p.c").write_text(c_src, encoding="utf-8")
        subprocess.run(["gcc", "-O2", "p.c", "-o", "p", "-lm"], cwd=d, check=True, capture_output=True)
        r = subprocess.run([str(d / "p")], capture_output=True, text=True, check=True, timeout=30)
        assert r.stdout.strip() == str(n)
        for line in r.stderr.splitlines():
            if line.startswith("uord="):
                return int(line.split("=")[1])
        raise AssertionError(f"uordblks tidak ditemukan di stderr: {r.stderr!r}")

    u_kecil = ukur_uordblks(2000)
    u_besar = ukur_uordblks(20000)
    assert u_besar - u_kecil < 65536, f"bocor longjmp: 2000={u_kecil}, 20000={u_besar}"


def test_foreach_reassign_snapshot(tmp_path):
    kode = '''xs = ["a", "b"]
untuk setiap x di xs
    tampil x
    xs = ["x", "y", "z"]
selesai
tampil panjang(xs)

tugas uji_ret()
    ys = ["satu", "dua"]
    untuk setiap y di ys
        ys = ["lain"]
        jika y == "dua"
            kembali y
        selesai
    selesai
    kembali ""
selesai
tampil uji_ret()

tugas uji_bc()
    ns = [1, 2, 3, 4]
    tot = 0
    untuk setiap n di ns
        ns = [99, 100]
        jika n == 2
            lanjut
        selesai
        jika n == 4
            berhenti
        selesai
        tot += n
    selesai
    kembali tot
selesai
tampil uji_bc()
'''
    p_niat = tmp_path / "snap.niat"
    p_niat.write_text(kode, encoding="utf-8")
    r_py = subprocess.run([sys.executable, "niat.py", str(p_niat)], capture_output=True, text=True, check=True)
    out_py = r_py.stdout.strip()
    assert out_py == "a\nb\n3\ndua\n4", f"PY tidak sesuai: {out_py!r}"

    c_src = transpile_ast_to_c(kode)
    (tmp_path / "snap.c").write_text(c_src, encoding="utf-8")
    subprocess.run(["gcc", "-O2", "snap.c", "-o", "snap", "-lm"], cwd=tmp_path, check=True, capture_output=True)
    r_c = subprocess.run([str(tmp_path / "snap")], capture_output=True, text=True, check=True)
    assert r_c.stdout.strip() == out_py

    # Pastikan codegen --wasm untuk mutasi list angka tetap valid (tidak pakai free/niat_str_list_push).
    kode_num = '''tugas uji_wasm()
    ns = [1, 2, 3]
    tot = 0
    untuk setiap n di ns
        ns = [10, 20]
        jika n == 2
            kembali tot
        selesai
        tot += n
    selesai
    kembali tot
selesai
'''
    w_src = transpile_ast_to_c(kode_num, wasm=True)
    assert "niat_free(" in w_src and "niat_str_list_push" not in w_src


def test_longjmp_raii_dan_kembali_dalam_coba(tmp_path):
    kode = '''tugas pecah_raii(n)
    ld = [1.5, 2.5, 3.5]
    ln = [1, 2, 3, 4]
    ls = ["satu-" + n, "dua-xxxxxxxxxxxxxxxxxxxxxxxx"]
    d = {"k": "nilai-" + n + "-xxxxxxxxxxxxxxxxxxxxxxxx"}
    untuk setiap s di ls
        ls = ["ganti"]
        x = angka("bukan_angka")
        kembali s + x
    selesai
    kembali panjang(ld) + panjang(ln) + panjang(ls) + panjang(d["k"])
selesai

tugas kembali_dari_coba()
    coba
        kembali 7
    tangkap
        kembali -1
    selesai
selesai

tugas jalankan(batas)
    i = 0
    gagal = 0
    selama i < batas
        i += 1
        coba
            pecah_raii(i)
        tangkap
            gagal += 1
        selesai
    selesai
    kembali gagal
selesai

tampil kembali_dari_coba()
tampil jalankan({n})
coba
    r = kembali_dari_coba()
    tampil r
    z = angka("tetap_tertangkap")
    tampil z
tangkap
    tampil "ok_luar"
selesai
'''
    def ukur_uordblks(n):
        c_src = transpile_ast_to_c(kode.replace("{n}", str(n)))
        c_src = '#include <malloc.h>\n' + c_src
        needle = '    niat_tmp_lepas(0);\n    return 0;'
        assert c_src.count(needle) == 1
        c_src = c_src.replace(
            needle,
            '    niat_tmp_lepas(0);\n    fprintf(stderr, "uord=%zu\\n", mallinfo2().uordblks);\n    return 0;',
            1,
        )
        d = tmp_path / f"raii_{n}"
        d.mkdir()
        (d / "p.c").write_text(c_src, encoding="utf-8")
        subprocess.run(["gcc", "-O2", "-Wall", "p.c", "-o", "p", "-lm"], cwd=d, check=True, capture_output=True)
        r = subprocess.run([str(d / "p")], capture_output=True, text=True, check=True, timeout=30)
        assert r.stdout.strip() == f"7\n{n}\n7\nok_luar", f"output={r.stdout!r}"
        for line in r.stderr.splitlines():
            if line.startswith("uord="):
                return int(line.split("=")[1])
        raise AssertionError(f"uordblks tidak ditemukan di stderr: {r.stderr!r}")

    u_kecil = ukur_uordblks(2000)
    u_besar = ukur_uordblks(20000)
    assert u_besar - u_kecil < 65536, f"bocor raii longjmp: 2000={u_kecil}, 20000={u_besar}"

    # Pastikan setelah kembali_dari_coba() di luar coba, _niat_in_try kembali 0 (error tidak longjmp ke frame mati).
    kode_luar = '''tugas kembali_dari_coba()
    coba
        kembali 1
    tangkap
        kembali 0
    selesai
selesai
tampil kembali_dari_coba()
tampil angka("bukan_angka")
'''
    c_luar = transpile_ast_to_c(kode_luar)
    dl = tmp_path / "luar"
    dl.mkdir()
    (dl / "l.c").write_text(c_luar, encoding="utf-8")
    subprocess.run(["gcc", "-O2", "l.c", "-o", "l", "-lm"], cwd=dl, check=True, capture_output=True)
    rl = subprocess.run([str(dl / "l")], capture_output=True, text=True, timeout=10)
    assert rl.returncode == 1 and "bukan angka" in rl.stderr, f"rc={rl.returncode} err={rl.stderr!r}"


def test_asan_ubsan_throw_dan_foreach_snapshot(tmp_path):
    if not asan_tersedia(tmp_path):
        pytest.skip("ASan/LeakSanitizer tidak bisa jalan di sini (mis. proot)")
    kode = '''tugas uji_throw()
    coba
        isi = baca("__file_tidak_ada_niat__.txt")
        kembali panjang(isi)
    tangkap e1
        coba
            x = angka("bukan_angka")
            kembali x
        tangkap e2
            kembali 1
        selesai
    selesai
    kembali 0
selesai

xs = ["a", "b"]
untuk setiap x di xs
    tampil x
    xs = ["x", "y", "z"]
selesai
tampil panjang(xs)
tampil uji_throw()

tugas uji_ret()
    ys = ["satu", "dua"]
    untuk setiap y di ys
        ys = ["lain"]
        jika y == "dua"
            kembali y
        selesai
    selesai
    kembali ""
selesai
tampil uji_ret()
'''
    exe = bangun(tmp_path, kode, "-g", "-O1", "-fsanitize=address,undefined",
                 "-fno-sanitize-recover=all")
    env = {**os.environ, "ASAN_OPTIONS": "detect_stack_use_after_return=1"}
    r = subprocess.run([str(exe)], capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == ["a", "b", "3", "1.0", "dua"]


def test_batch5_break_continue_coba_dan_mod_edge(tmp_path):
    kode_luar = '''i = 0
selama i < 3
    i += 1
    coba
        jika i == 1
            lanjut
        selesai
        jika i == 2
            berhenti
        selesai
    tangkap
        tampil "SALAH_TANGKAP"
    selesai
selesai
x = angka("bukan_angka")
tampil x
'''
    dl = tmp_path / "bc_luar"
    dl.mkdir()
    (dl / "l.c").write_text(transpile_ast_to_c(kode_luar), encoding="utf-8")
    subprocess.run(["gcc", "-O2", "-Wall", "l.c", "-o", "l", "-lm"], cwd=dl, check=True, capture_output=True)
    rl = subprocess.run([str(dl / "l")], capture_output=True, text=True, timeout=10)
    assert rl.returncode == 1 and "bukan angka" in rl.stderr and "SALAH_TANGKAP" not in rl.stdout, (
        f"rc={rl.returncode} out={rl.stdout!r} err={rl.stderr!r}"
    )

    kode_ok = '''coba
    i = 0
    selama i < 3
        i += 1
        coba
            jika i == 1
                lanjut
            selesai
            jika i == 2
                berhenti
            selesai
        tangkap
            tampil "SALAH_INNER"
        selesai
    selesai
    z = angka("tetap_ke_outer")
    tampil z
tangkap
    tampil "OUTER_OK"
selesai
x = 10
x %= "3"
tampil x
tampil (-1) % 3
tampil 1 % (-3)
tampil (-6) % 3
tampil (-7) % (-3)
a = -7
a %= 3
tampil a
arr = [-1]
arr[0] %= 3
tampil arr[0]
'''
    dok = tmp_path / "bc_ok"
    dok.mkdir()
    (dok / "o.c").write_text(transpile_ast_to_c(kode_ok), encoding="utf-8")
    subprocess.run(["gcc", "-O2", "-Wall", "o.c", "-o", "o", "-lm"], cwd=dok, check=True, capture_output=True)
    ro = subprocess.run([str(dok / "o")], capture_output=True, text=True, check=True, timeout=10)
    assert ro.stdout.splitlines() == ["OUTER_OK", "1.0", "2", "-2", "0", "-1", "2", "2"], ro.stdout

    from niat_ast.typecheck import SemanticError
    with pytest.raises(SemanticError):
        transpile_ast_to_c('s = "10"\ns %= 3\n')


def test_asan_ubsan_callee_raii_dan_break_continue_coba(tmp_path):
    if not asan_tersedia(tmp_path):
        pytest.skip("ASan/LeakSanitizer tidak bisa jalan di sini (mis. proot)")
    kode = '''tugas callee_pecah(n)
    ld = [1.5, 2.5]
    ln = [10, 20]
    ls = ["p-" + n, "q-xxxxxxxxxxxxxxxxxxxxxxxx"]
    d = {"k": "nilai-" + n + "-xxxxxxxxxxxxxxxxxxxxxxxx"}
    untuk setiap s di ls
        ls = ["ganti"]
        x = angka("bukan_angka")
        kembali s + x
    selesai
    kembali panjang(ld) + panjang(ln) + panjang(ls) + panjang(d["k"])
selesai

gagal = 0
k = 0
selama k < 5
    k += 1
    coba
        jika k == 2
            lanjut
        selesai
        callee_pecah(k)
    tangkap
        gagal += 1
    selesai
selesai
tampil gagal
coba
    j = 0
    selama j < 3
        j += 1
        coba
            berhenti
        tangkap
            tampil "SALAH"
        selesai
    selesai
    callee_pecah(99)
tangkap
    tampil "CALLEE_OUTER_OK"
selesai
'''
    exe = bangun(tmp_path, kode, "-g", "-O1", "-fsanitize=address,undefined",
                 "-fno-sanitize-recover=all")
    env = {**os.environ, "ASAN_OPTIONS": "detect_stack_use_after_return=1"}
    r = subprocess.run([str(exe)], capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == ["4", "CALLEE_OUTER_OK"]
