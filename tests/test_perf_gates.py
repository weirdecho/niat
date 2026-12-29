import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from niat_ast.codegen_c import transpile_ast_to_c


def _compile_and_run(td: Path, name: str, code: str, cc: str = "gcc", expect_rc: int = 0):
    c_src = transpile_ast_to_c(code, safe=True)
    cf = td / f"{name}.c"
    bf = td / name
    cf.write_text(c_src, encoding="utf-8")
    subprocess.run(
        [cc, "-O3", "-Wall", "-Wextra", "-Wno-unused-function",
         "-Wno-parentheses-equality", str(cf), "-o", str(bf), "-lm"],
        check=True, capture_output=True, text=True,
    )
    r = subprocess.run([str(bf)], capture_output=True, text=True)
    assert r.returncode == expect_rc, (name, r.returncode, r.stdout, r.stderr)
    return c_src, r


def test_gate1_temp_pool_loop_elision():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        k_num = "i = 0\nacc = 0\nselama i < 10\n    acc += i\n    i += 1\nselesai\ntampil acc\n"
        c_num, r_num = _compile_and_run(td, "g1_num", k_num)
        main_num = c_num[c_num.index("int main("):]
        assert main_num.count("niat_tmp_lepas(") == 1, main_num
        assert r_num.stdout.strip() == "45"

        k_str = 'i = 0\ns = ""\nselama i < 3\n    s = s + "a"\n    i += 1\nselesai\ntampil s\n'
        c_str, r_str = _compile_and_run(td, "g1_str", k_str)
        main_str = c_str[c_str.index("int main("):]
        assert main_str.count("niat_tmp_lepas(") >= 2, main_str
        assert r_str.stdout.strip() == "aaa"


def test_gate2_imod_and_nzd_proofs():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        k = (
            "s = 12345\n"
            "s = (s * 17364 + 12345) % 65521\n"
            "tampil s\n"
            "tampil (-1) % 4\n"
            "tampil (-5) % 4\n"
            "tampil (-1) % 3\n"
            "tampil 1 % (-3)\n"
            "tampil (-7) % (-3)\n"
            "a = -7\na %= 4\ntampil a\n"
            "arr = [-1]\narr[0] %= 4\ntampil arr[0]\n"
            "x = -0.25\ntampil x % 4\n"
        )
        c_src, r = _compile_and_run(td, "g2_mod", k)
        main_p = c_src[c_src.index("int main("):]
        assert "& 3UL" in main_p and "% 65521L" in main_p
        lines = r.stdout.splitlines()
        assert lines[:8] == ["51734", "3", "3", "2", "-2", "-1", "1", "3"], lines
        assert abs(float(lines[8]) - 3.75) < 1e-12, lines[8]

        _, rz = _compile_and_run(td, "g2_div0", "u = -0.5\ntampil 1.0 / (u + 0.5)\n", expect_rc=1)
        assert "nol" in rz.stderr.lower(), rz.stderr

        # Sudut tepi IEEE-754: (-1e-18, ditulis tanpa notasi ilmiah) % 4 membulat ke 4.0, sehingga 3 - a == -1.0 dan (-1.0) % 5 == 4.0
        k_eps = (
            "x = -1.0 / (1000000000.0 * 1000000000.0)\n"
            "a = x % 4\n"
            "b = 3 - a\n"
            "tampil a\n"
            "tampil b\n"
            "tampil b % 5\n"
            "tampil (3 - ((-1.0 / (1000000000.0 * 1000000000.0)) % 4)) % 5\n"
        )
        _, re_eps = _compile_and_run(td, "g2_ieee_eps", k_eps)
        ep = [float(ln) for ln in re_eps.stdout.splitlines()]
        assert ep == [4.0, -1.0, 4.0, 4.0], ep


def test_gate3_cold_trap_and_cse():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        k = "a = [10, 20]\na[0] = a[0] + 5\na[1] %= 6\ntampil a[0]\ntampil a[1]\n"
        c_src, r = _compile_and_run(td, "g3_ok", k)
        assert "niat_bounds_fail" in c_src
        main_p = c_src[c_src.index("int main("):]
        assert main_p.count("niat_bounds_check(") == 4, main_p
        assert r.stdout.splitlines() == ["15", "2"]

        for nm, code in [
            ("g3_neg", "a = [10, 20]\ntampil a[-1]\n"),
            ("g3_hi", "a = [10, 20]\ntampil a[2]\n"),
            ("g3_slot", "a = [10, 20]\na[-1] = a[-1] + 5\n"),
            ("g3_while", "a = [10, 20]\ni = 0\nselama a[i] != 0\n    v = a[i]\n    i += 1\nselesai\n"),
        ]:
            _, rb = _compile_and_run(td, nm, code, expect_rc=1)
            assert "out of bounds" in rb.stderr.lower(), (nm, rb.stderr)

        _, rc = _compile_and_run(
            td, "g3_try",
            'a = [10, 20]\ncoba\n    tampil a[5]\ntangkap\n    tampil "OK_TRY"\nselesai\n',
        )
        assert rc.stdout.strip() == "OK_TRY"


def test_gate4_switch_lowering_and_guards():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        k_cnt = (
            "i = 0\ns = 0\nselama i < 5\n    i += 1\n"
            "    jika i == 1\n        s += 1\n"
            "    lain jika i == 2\n        lanjut\n"
            "    lain jika i == 3\n        s += 3\n"
            "    lain jika i == 4\n        s += 4\n"
            "    lain\n        s += 5\n    selesai\n"
            "    s += 10\nselesai\ntampil s\n"
        )
        c_cnt, r_cnt = _compile_and_run(td, "g4_cnt", k_cnt)
        assert "switch (i)" in c_cnt and r_cnt.stdout.strip() == "53"

        k_brk = (
            "i = 0\ns = 0\nselama i < 6\n"
            "    jika i == 0\n        s += 1\n"
            "    lain jika i == 1\n        s += 2\n"
            "    lain jika i == 2\n        s += 4\n"
            "    lain jika i == 3\n        berhenti\n    selesai\n"
            "    i += 1\nselesai\ntampil s\n"
        )
        c_brk, r_brk = _compile_and_run(td, "g4_brk", k_brk)
        assert "switch (" not in c_brk and r_brk.stdout.strip() == "7"

        k_dup = (
            'x = 2\njika x == 1\n    tampil "a"\n'
            'lain jika x == 2\n    tampil "b1"\n'
            'lain jika x == 2\n    tampil "b2"\n'
            'lain jika x == 3\n    tampil "c"\nselesai\n'
        )
        c_dup, r_dup = _compile_and_run(td, "g4_dup", k_dup)
        assert "switch (" not in c_dup and r_dup.stdout.strip() == "b1"


def test_gate5_static_lists_and_cli_cc():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        k_u8 = "code = [0, 1, 255]\ni = 0\nselama i < 3\n    tampil code[i]\n    i += 1\nselesai\n"
        cc = "clang" if shutil.which("clang") else "gcc"
        c_u8, r_u8 = _compile_and_run(td, "g5_u8", k_u8, cc=cc)
        assert "static const unsigned char code[3] = { 0, 1, 255 };" in c_u8
        assert r_u8.stdout.splitlines() == ["0", "1", "255"]

        _, roob = _compile_and_run(td, "g5_u8_oob", "code = [1, 2, 3]\ntampil code[3]\n", expect_rc=1)
        assert "out of bounds" in roob.stderr.lower()

        c_rng, r_rng = _compile_and_run(td, "g5_rng", "arr = [-5, 300]\ntampil arr[0]\ntampil arr[1]\n")
        assert "long arr[2] = { -5L, 300L };" in c_rng and r_rng.stdout.splitlines() == ["-5", "300"]

        k_rec = (
            "tugas f(n)\n    st = [0.0, 0.0]\n    st[0] = n\n"
            "    jika n > 0\n        st[1] = f(n - 1)\n    selesai\n"
            "    kembali st[0] + st[1]\nselesai\ntampil f(5)\n"
        )
        c_rec, r_rec = _compile_and_run(td, "g5_rec", k_rec)
        assert "double st[2] = { 0.0, 0.0 };" in c_rec and "static double st" not in c_rec
        assert r_rec.stdout.strip() == "15.0"

        c_len, r_len = _compile_and_run(td, "g5_len", "xs = [1, 2, 3]\ntampil panjang(xs)\n")
        assert "static const unsigned char xs" not in c_len and r_len.stdout.strip() == "3"

        c_sum, r_sum = _compile_and_run(td, "g5_sum", "xs = [1, 2, 3]\ntampil jumlah dari xs\n")
        assert "static const unsigned char xs" not in c_sum and float(r_sum.stdout.strip()) == 6.0

        c_app, r_app = _compile_and_run(td, "g5_app", "xs = [1, 2]\ntambah 3 ke xs\ntampil xs[2]\n")
        assert "static const unsigned char xs" not in c_app and r_app.stdout.strip() == "3"

        src_cli = td / "cli.nt"
        src_cli.write_text("tampil 40 + 2\n", encoding="utf-8")
        out_cli = td / "cli_bin"
        if shutil.which("clang"):
            r_ok = subprocess.run(
                [sys.executable, "-m", "niat_ast", "--build", str(src_cli), "--cc", "clang", "-o", str(out_cli)],
                capture_output=True, text=True,
            )
            assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
            assert subprocess.run([str(out_cli)], capture_output=True, text=True, check=True).stdout.strip() == "42"
        r_bad = subprocess.run(
            [sys.executable, "-m", "niat_ast", "--build", str(src_cli), "--cc", "tcc", "-o", str(out_cli)],
            capture_output=True, text=True,
        )
        assert r_bad.returncode != 0
        for bad_cc in ("clang", "gcc"):
            r_wc = subprocess.run(
                [sys.executable, "-m", "niat_ast", "--build", str(src_cli), "--win", "--cc", bad_cc, "-o", str(td / "w.exe")],
                capture_output=True, text=True,
            )
            assert r_wc.returncode != 0 and "--cc" in (r_wc.stdout + r_wc.stderr), (bad_cc, r_wc.stdout, r_wc.stderr)

        niat_py = str(ROOT / "niat.py")
        if shutil.which("clang"):
            out_cli2 = td / "cli_niat_py"
            r_np = subprocess.run(
                [sys.executable, niat_py, "--build", str(src_cli), "--cc", "clang", "-o", str(out_cli2)],
                capture_output=True, text=True,
            )
            assert r_np.returncode == 0, r_np.stdout + r_np.stderr
            assert subprocess.run([str(out_cli2)], capture_output=True, text=True, check=True).stdout.strip() == "42"
        r_np_bad = subprocess.run(
            [sys.executable, niat_py, "--build", str(src_cli), "--cc", "tcc", "-o", str(out_cli)],
            capture_output=True, text=True,
        )
        assert r_np_bad.returncode != 0
        r_np_leg = subprocess.run(
            [sys.executable, niat_py, "--build", "--legacy", "--cc", "clang", str(src_cli)],
            capture_output=True, text=True,
        )
        assert r_np_leg.returncode != 0


if __name__ == "__main__":
    test_gate1_temp_pool_loop_elision()
    test_gate2_imod_and_nzd_proofs()
    test_gate3_cold_trap_and_cse()
    test_gate4_switch_lowering_and_guards()
    test_gate5_static_lists_and_cli_cc()
    print("ALL PERF GATE TESTS PASSED (5/5)")
