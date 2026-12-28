from pathlib import Path
"""Tes ringan CLI & codegen target Windows (--win) Level 1 tanpa memerlukan MinGW."""
import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from niat_ast import __main__ as niat_main
from niat_ast.codegen_c import transpile_ast_to_c


def test_codegen_native_punya_guard_win32():
    c_code = transpile_ast_to_c('tampil "halo dunia"\n', wasm=False)
    assert "#ifdef _WIN32" in c_code
    assert "#define WIN32_LEAN_AND_MEAN" in c_code
    assert "#include <windows.h>" in c_code
    assert "SetConsoleOutputCP(CP_UTF8);" in c_code
    assert "QueryPerformanceCounter" in c_code
    assert "QueryPerformanceFrequency" in c_code
    assert "clock_gettime(CLOCK_MONOTONIC, &ts);" in c_code


def test_codegen_wasm_bebas_win32():
    c_code = transpile_ast_to_c("tugas tambah(a, b)\n    kembali a + b\nselesai\n", wasm=True)
    assert "windows.h" not in c_code
    assert "SetConsoleOutputCP" not in c_code
    assert "QueryPerformanceCounter" not in c_code


def test_win_tanpa_mingw_pesan_error_jelas(tmp_path, capsys):
    src = tmp_path / "halo.nt"
    src.write_text('tampil "halo"\n', encoding="utf-8")
    out = tmp_path / "halo"
    with patch.object(niat_main.shutil, "which", return_value=None) as mock_which:
        with pytest.raises(SystemExit) as exc:
            niat_main.build_ast(str(src), output=str(out), win=True)
    assert exc.value.code == 1
    mock_which.assert_called_once_with("x86_64-w64-mingw32-gcc")
    captured = capsys.readouterr()
    assert "x86_64-w64-mingw32-gcc" in captured.err
    assert not (tmp_path / "halo.exe.c").exists()


def test_win_command_tanpa_march_native_dan_flto(tmp_path):
    src = tmp_path / "hitung.nt"
    src.write_text("tampil 1 + 2\n", encoding="utf-8")
    out = tmp_path / "hitung"
    expected_exe = str(tmp_path / "hitung.exe")

    def fake_run(cmd, capture_output=True, text=True):
        with open(expected_exe, "wb") as f:
            f.write(b"MZ")
        res = MagicMock()
        res.returncode = 0
        res.stderr = ""
        return res

    with patch.object(niat_main.shutil, "which", return_value="/usr/bin/x86_64-w64-mingw32-gcc"):
        with patch.object(niat_main.subprocess, "run", side_effect=fake_run) as mock_run:
            niat_main.build_ast(str(src), output=str(out), win=True)

    cmd = mock_run.call_args[0][0]
    assert cmd[0] == "x86_64-w64-mingw32-gcc"
    assert "-O3" in cmd
    assert "-s" in cmd
    assert "-lm" in cmd
    assert "-lws2_32" in cmd
    assert cmd.index("-lws2_32") > next(i for i, x in enumerate(cmd) if x.endswith(".c"))
    assert "-march=native" not in cmd
    assert "-flto" not in cmd
    assert cmd[cmd.index("-o") + 1] == expected_exe


@pytest.mark.parametrize("snippet", [
    "srv = http_listen(8080)
",
    "srv = http_dengar(8080)
",
    "srv = http_server(8080)
",
])
def test_win_mengizinkan_http_level2(tmp_path, snippet):
    src = tmp_path / "web.nt"
    src.write_text(snippet, encoding="utf-8")
    out = tmp_path / "web"
    expected_exe = str(out) + ".exe"
    captured_c = {}

    def fake_run(cmd, capture_output=True, text=True):
        c_path = next(x for x in cmd if x.endswith(".c"))
        captured_c["text"] = Path(c_path).read_text(encoding="utf-8")
        with open(expected_exe, "wb") as f:
            f.write(b"MZ")
        res = MagicMock()
        res.returncode = 0
        res.stderr = ""
        return res

    with patch.object(niat_main.shutil, "which", return_value="/usr/bin/x86_64-w64-mingw32-gcc"):
        with patch.object(niat_main.subprocess, "run", side_effect=fake_run) as mock_run:
            niat_main.build_ast(str(src), output=str(out), win=True)

    cmd = mock_run.call_args[0][0]
    assert "-lws2_32" in cmd
    assert cmd.index("-lws2_32") > next(i for i, x in enumerate(cmd) if x.endswith(".c"))
    assert "WSAPoll" in captured_c["text"]
    assert "WSAStartup" in captured_c["text"]
    assert "winsock2.h" in captured_c["text"]


def test_win_string_http_bukan_false_positive(tmp_path):
    src = tmp_path / "teks.nt"
    src.write_text('tampil "contoh http_listen(8080)"\n', encoding="utf-8")
    assert not niat_main._source_uses_http(src.read_text(encoding="utf-8"))


def test_niat_py_forwarding_win_usage():
    niat_py = os.path.join(ROOT, "niat.py")
    res = subprocess.run([sys.executable, niat_py, "--win"], capture_output=True, text=True)
    assert res.returncode == 1
    assert "--win" in res.stdout
    res_bad = subprocess.run([sys.executable, niat_py, "dummy.nt", "--win"], capture_output=True, text=True)
    assert res_bad.returncode == 1
    assert "harus diletakkan sebelum nama file" in res_bad.stdout


def test_niat_py_tolak_legacy_dan_win(tmp_path):
    src = tmp_path / "hi.nt"
    src.write_text('tampil "hi"\n', encoding="utf-8")
    for flags in (["--build", "--legacy", "--win"], ["--build", "--win", "--legacy"]):
        r = subprocess.run(
            [sys.executable, os.path.join(ROOT, "niat.py"), *flags, str(src)],
            capture_output=True,
            text=True,
            cwd=ROOT,
        )
        assert r.returncode == 1, f"{flags}: rc={r.returncode} out={r.stdout!r} err={r.stderr!r}"
        assert "--win tidak didukung pada mode --legacy" in (r.stdout + r.stderr)
