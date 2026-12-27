#!/usr/bin/env python3
"""Load tester HTTP untuk server Niat.

  python3 tests/bench_http.py --port 8080 --pid $(pgrep -x web_hello)
"""
import argparse, asyncio, time
from collections import Counter


async def baca_respons(r):
    head = await r.readuntil(b"\r\n\r\n")
    info = head.lower()
    panjang = int(info.split(b"content-length:")[1].split(b"\r\n")[0])
    await r.readexactly(panjang)
    return head.startswith(b"HTTP/1.1 200"), b"connection: close" in info


async def klien(a, keep, selesai, lat, err):
    req = (f"GET {a.path} HTTP/1.1\r\nHost: {a.host}\r\n"
           f"Connection: {'keep-alive' if keep else 'close'}\r\n\r\n").encode()
    w = None
    while time.monotonic() < selesai:
        t = time.monotonic()
        try:
            async with asyncio.timeout(a.timeout):
                if w is None:
                    r, w = await asyncio.open_connection(a.host, a.port)
                w.write(req)
                await w.drain()
                ok, tutup = await baca_respons(r)
            if ok:
                lat.append((time.monotonic() - t) * 1000)
            else:
                err["STATUS"] += 1
        except TimeoutError:
            err["TIMEOUT"] += 1
            tutup = True
        except asyncio.IncompleteReadError:
            err["EOF"] += 1
            tutup = True
        except OSError as e:
            err[type(e).__name__] += 1
            tutup = True
            await asyncio.sleep(0.05)
        if tutup or not keep:
            if w:
                w.close()
            w = None
    if w:
        w.close()


def memori(pid):
    if not pid:
        return "-"
    with open(f"/proc/{pid}/status") as f:
        d = dict(baris.split(":", 1) for baris in f)
    return f"{d['Name'].strip()} {d['VmHWM'].strip()}"


async def satu(a, c, keep):
    lat, err = [], Counter()
    mulai = time.monotonic()
    await asyncio.gather(*(klien(a, keep, mulai + a.durasi, lat, err) for _ in range(c)))
    lama = time.monotonic() - mulai
    lat.sort()
    p = lambda q: lat[min(len(lat) - 1, int(q * len(lat)))] if lat else 0
    return len(lat) / lama, len(lat), sum(err.values()), p(.5), p(.99), dict(err) or "-"


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--path", default="/api")
    ap.add_argument("--durasi", type=float, default=10)
    ap.add_argument("--ulang", type=int, default=3)
    ap.add_argument("--timeout", type=float, default=5)
    ap.add_argument("--pid", type=int)
    ap.add_argument("-c", type=int, nargs="+", default=[1, 50, 100, 500])
    a = ap.parse_args()
    print("mode       |   c |     ok |  err |   req/s |  p50 ms |  p99 ms | detail (median)")
    for keep in (False, True):
        for c in a.c:
            hasil = [await satu(a, c, keep) for _ in range(a.ulang)]
            rps, ok, _, p50, p99, _ = sorted(hasil, key=lambda h: h[0])[len(hasil) // 2]
            total_err = sum(h[2] for h in hasil)
            detail = Counter()
            for h in hasil:
                if h[5] != "-":
                    detail.update(h[5])
            print(f"{'keep-alive' if keep else 'close':10} | {c:3} | {ok:6} | {total_err:4} | {rps:7.0f} "
                  f"| {p50:7.2f} | {p99:7.2f} | {dict(detail) or '-'}", flush=True)
    print("memori server:", memori(a.pid))


asyncio.run(main())
