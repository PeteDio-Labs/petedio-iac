"""Encode rendered frames and their captions into one MP4. Plain Python, so Blender and the frame farm share it."""
import subprocess
from pathlib import Path


def assemble(ffmpeg: str, job: dict, total: int, frames_dir: Path, job_dir: Path, mp4: Path, scale: int = 100) -> None:
    fps = job["fps"]
    seconds = total / fps
    w, h = job["width"] * scale // 100, job["height"] * scale // 100
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-framerate", str(fps), "-i", str(frames_dir / "%04d.jpg")]
    chain, last = [], "0:v"
    for i, cap in enumerate(job.get("captions", []), 1):
        a, b = cap["from"], cap["to"]
        cmd += ["-loop", "1", "-framerate", str(fps), "-t", str(seconds), "-i", str(job_dir / cap["file"])]
        chain.append(f"[{i}:v]scale={w}:{h},format=rgba,fade=in:st={max(a, 0)}:d=0.25:alpha=1,fade=out:st={b - .25}:d=0.25:alpha=1[c{i}]")
        chain.append(f"[{last}][c{i}]overlay=eof_action=pass[v{i}]")
        last = f"v{i}"
    # Even sides, TV range: the JPEG frames are full range.
    chain.append(f"[{last}]crop=trunc(iw/2)*2:trunc(ih/2)*2,scale=in_range=pc:out_range=tv,format=yuv420p[even]")
    part = mp4.with_name("video.part.mp4")
    cmd += ["-filter_complex", ";".join(chain), "-map", "[even]"]
    cmd += ["-t", str(seconds), "-c:v", "libx264", "-crf", "20", "-color_range", "tv", "-movflags", "+faststart", str(part)]
    subprocess.run(cmd, check=True)
    part.replace(mp4)
