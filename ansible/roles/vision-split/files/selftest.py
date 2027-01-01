#!/usr/bin/env python3
"""Sends one picture to the running service and prints what the card read. Usage: selftest.py <host> <port>"""
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import zlib


def png(w, h):
    rows = b"".join(b"\x00" + bytes((x * 255 // w, y * 255 // h, 128)[c] for x in range(w) for c in range(3)) for y in range(h))
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    head = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def used_mib():
    out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.used,memory.total", "--format=csv,noheader"],
                         capture_output=True, text=True, check=True).stdout
    return next(line for line in out.splitlines() if "3060 Ti" in line)


url = f"http://{sys.argv[1]}:{sys.argv[2]}/encode"
before = used_mib()
done = threading.Event()
peak = [0]


def watch():
    while not done.is_set():
        peak[0] = max(peak[0], int(used_mib().split(",")[1].split()[0]))
        time.sleep(0.2)


t = threading.Thread(target=watch)
t.start()
start = time.time()
try:
    with urllib.request.urlopen(urllib.request.Request(url, data=png(1280, 720), method="POST"), timeout=120) as res:
        body = res.read()
        answer = res.headers.get("x-vision-answer", "")
finally:
    done.set()
    t.join()
if len(body) < 20 or body[:4] != b"SVE1" or not answer.startswith("OK "):
    sys.exit(f"selftest: the service did not return embeddings: {answer!r}, {len(body)} bytes")
print(f"selftest: {answer}; {len(body)} bytes in {time.time() - start:.1f} s")
print(f"selftest: card before [{before}], highest seen {peak[0]} MiB")
