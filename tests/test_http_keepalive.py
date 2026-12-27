"""Runtime HTTP native: keep-alive, pipelining, klien lambat/putus."""
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not shutil.which("gcc") or sys.platform != "linux",
                                reason="butuh gcc di Linux")


@pytest.fixture(scope="module")
def port(tmp_path_factory):
    d = tmp_path_factory.mktemp("http")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
    (d / "s.nt").write_text(
        f'srv = http_listen({p})\ni = 1\nselama i > 0\n'
        '    cli = http_accept(srv)\n    q = http_path(cli)\n'
        '    http_html(cli, "path=" + q)\nselesai\n', encoding="utf-8")
    subprocess.run([sys.executable, str(ROOT / "niat.py"), "--build", "s.nt"],
                   cwd=d, check=True, capture_output=True)
    proses = subprocess.Popen([str(d / "s")])
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", p), 0.1).close()
            break
        except OSError:
            time.sleep(0.05)
    yield p
    assert proses.poll() is None, "server mati saat diuji"
    proses.kill()
    proses.wait()


def sambung(port):
    return socket.create_connection(("127.0.0.1", port), 3)


def get(path, extra=""):
    return f"GET {path} HTTP/1.1\r\nHost: x\r\n{extra}\r\n".encode()


def baca_sampai(s, tanda):
    data = b""
    while tanda not in data:
        bagian = s.recv(4096)
        assert bagian, data
        data += bagian
    return data


def test_keep_alive_dan_pipelining(port):
    with sambung(port) as s:
        s.sendall(get("/a"))
        assert b"keep-alive" in baca_sampai(s, b"path=/a")
        s.sendall(get("/b") + get("/c"))
        baca_sampai(s, b"path=/c")


def test_request_terpotong_tidak_memblokir(port):
    with sambung(port) as lambat, sambung(port) as cepat:
        lambat.sendall(b"GET /lambat HT")
        cepat.sendall(get("/cepat"))
        baca_sampai(cepat, b"path=/cepat")
        lambat.sendall(b"TP/1.1\r\n\r\n")
        baca_sampai(lambat, b"path=/lambat")


def test_body_dikonsumsi(port):
    with sambung(port) as s:
        s.sendall(b"POST /p HTTP/1.1\r\nContent-Length: 5\r\n\r\nhalo!" + get("/q"))
        baca_sampai(s, b"path=/q")


def test_connection_close(port):
    with sambung(port) as s:
        s.sendall(get("/x", "Connection: close\r\n"))
        baca_sampai(s, b"path=/x")
        assert s.recv(10) == b""


def test_klien_putus_tidak_mematikan_server(port):
    for _ in range(50):
        with sambung(port) as s:
            s.sendall(get("/putus") * 5)
    with sambung(port) as s:
        s.sendall(get("/hidup"))
        baca_sampai(s, b"path=/hidup")
