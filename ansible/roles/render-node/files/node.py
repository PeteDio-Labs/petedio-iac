"""Render frames of another host's job on one card (PET-1383). One process per card.

    python3 node.py --farm http://192.168.50.246:8530 --lane 1660s --gpu GPU-<uuid> \
        --ollama http://127.0.0.1:11435 --blender /opt/blender/blender --root /var/lib/render-node

It holds no credential and pushes nothing. While no farm answers, it waits. It starts Blender only when no
chat model sits on its card, and Blender stops between frames when one loads, so Qwen wins the card back.
"""
import argparse
import http.client
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import anim_job  # noqa: E402
import farm_client  # noqa: E402

ANIMATOR = Path(__file__).resolve().parent / "render_anim.py"
IDLE = 15
POLL = 5
LOST = 60  # seconds without finding this job on the farm before Blender is stopped
STALL = 600  # seconds with no change in the frames folder before Blender counts as hung: the farm's claim expiry


def step(client: farm_client.Client, root: Path, blender: Path, gpu: str, spare: bool = False) -> str:
    """Join the job the farm serves, once. Returns idle, busy, ran or failed."""
    if spare and not client.all_cards():  # a spare card serves Qwen unless render mode is on
        client.drop()  # no Blender runs here now, so Qwen may have the card
        return "idle"
    info = client.job()
    if not info:
        return "idle"
    client.hello()  # Thalamus sees this and unloads the card
    if client.busy():
        return "busy"
    names, key = info.get("files"), info.get("key")
    if not isinstance(key, str) or not anim_job.JOB_ID.fullmatch(key) or not isinstance(names, list):
        return "failed"
    if not all(isinstance(n, str) and anim_job.allowed(n) for n in names) or len(names) > anim_job.MAX_FILES:
        return "failed"
    src, out = root / key / "job", root / key / "out"
    if not src.exists():
        shutil.rmtree(root, ignore_errors=True)  # one job at a time: the last one's files go
        files = {n: client.file(n) for n in names}
        anim_job.check(files)  # the same gate as the host's, before Blender sees a byte
        part = src.with_name("job.tmp")  # renamed whole, so a crash leaves no half job
        part.mkdir(parents=True)
        for name, data in files.items():
            (part / name).write_bytes(data)
        part.replace(src)
    (out / "frames").mkdir(parents=True, exist_ok=True)
    cmd = [str(blender), "-b", "--factory-startup", "--python-exit-code", "2", "-P", str(ANIMATOR), "--",
           str(src), str(out), "--farm", client.base, "--lane", client.lane, "--key", key]
    if client.ollama:
        cmd += ["--ollama", client.ollama]
    env = {**os.environ, "CUDA_VISIBLE_DEVICES": gpu}
    if spare:
        client.hello()  # again, after the files: the farm refuses it if the mode has ended, and Blender stays off
    p = subprocess.Popen(cmd, env=env)
    seen, mark, moved = time.monotonic(), 0, 0.0
    stopped = False
    try:
        while p.poll() is None and time.monotonic() - seen < LOST:
            time.sleep(POLL)
            now, changed = time.monotonic(), (out / "frames").stat().st_mtime_ns  # a frame was written or removed
            if changed != mark:
                mark, moved = changed, now
            elif now - moved > STALL:
                break  # hung while the farm still serves this job, or serves it again
            try:
                if spare and not client.all_cards():  # asked first: it answers even after the job has closed
                    stopped = True
                    break  # render mode ended or Qwen borrowed the card, so it goes back now
                if (client.job() or {}).get("key") != key:
                    continue  # another job: this one is over, so send no check-in that holds the card
                client.hello()
                seen = time.monotonic()
            except (OSError, http.client.HTTPException):
                pass  # the farm closed, or its job is complete (404)
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
    if stopped:  # after the kill, so Blender cannot claim another frame behind it
        try:
            client.drop()
        except (OSError, http.client.HTTPException):
            pass  # the claim runs out on its own
    return "ran" if p.returncode == 0 else "failed"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="node")
    ap.add_argument("--farm", required=True)
    ap.add_argument("--lane", required=True, help="the Cortex lane id of this card")
    ap.add_argument("--gpu", required=True, help="CUDA_VISIBLE_DEVICES for Blender: the card's UUID")
    ap.add_argument("--ollama", required=True, help="the Ollama on this card")
    ap.add_argument("--blender", type=Path, required=True)
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--spare", action="store_true", help="render only while render mode is on")
    a = ap.parse_args(argv)
    client = farm_client.Client(a.farm, a.lane, a.ollama)
    client.spare = a.spare
    said = ""
    while True:
        try:
            ran = step(client, a.root, a.blender, a.gpu, a.spare)
        except (OSError, ValueError, http.client.HTTPException) as e:
            ran = "idle" if isinstance(e, OSError) else "failed"
        if ran != said:
            print(f"node: lane={a.lane} {ran}", flush=True)
            said = ran
        time.sleep(IDLE * 4 if ran == "failed" else IDLE)


if __name__ == "__main__":
    sys.exit(main())
