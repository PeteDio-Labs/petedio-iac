"""An animation job: a scene, its motion and its captions, as data only. Standard library only.

A job holds `job.json`, `anim.json`, `scene.glb` and optional `cap<n>.png` files, and nothing else.
`check()` runs before Blender sees a byte. No job carries code, and a glTF that names a file or an
address outside itself is refused, because Blender would read it.
"""
import json
import re
import struct

JOB_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")
CAPTION = re.compile(r"cap\d{1,2}\.png")
REQUIRED = ("job.json", "anim.json", "scene.glb")
MAX_BYTES = {"job.json": 64_000, "anim.json": 8_000_000, "scene.glb": 40_000_000}
MAX_CAPTION = 2_000_000
MAX_FILES = 40
MAX_FRAMES = 1800
HEX = re.compile(r"[0-9a-f]{6}")


def allowed(name: str) -> int:
    """The size cap for a file name, or 0 when a job may not hold it."""
    return MAX_BYTES.get(name, MAX_CAPTION if CAPTION.fullmatch(name) else 0)


def need(ok: bool, why: str) -> None:
    if not ok:
        raise ValueError(why)


def number(v, lo: float, hi: float) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi


def check_glb(data: bytes) -> None:
    need(len(data) >= 20 and data[:4] == b"glTF", "scene.glb is not a binary glTF")
    size, kind = struct.unpack_from("<I4s", data, 12)
    need(kind == b"JSON" and 20 + size <= len(data), "scene.glb has no JSON chunk")
    doc = json.loads(data[20:20 + size])
    need(isinstance(doc, dict), "scene.glb JSON is not an object")

    def walk(node) -> None:
        if isinstance(node, dict):
            need("uri" not in node, "scene.glb names a uri; embed everything")
            node = list(node.values())
        if isinstance(node, list):
            for child in node:
                walk(child)

    walk(doc)


def quality(job: dict) -> str:
    """`high` for 1080p or more at 64 samples or more, else `light`."""
    return "high" if min(job["width"], job["height"]) >= 1080 and job["samples"] >= 64 else "light"


def settings(job: dict, frames: int, seconds: float | None) -> dict:
    """What `render.json` records beside a video. `seconds` is the run that wrote it, or None if unknown."""
    return {"quality": quality(job), **{k: job[k] for k in ("width", "height", "samples", "fps")},
            "frames": frames, "seconds": None if seconds is None else round(seconds)}


def check(files: dict[str, bytes]) -> dict:
    """Return the parsed job, or raise ValueError."""
    need(len(files) <= MAX_FILES, f"a job holds at most {MAX_FILES} files")
    for name, data in files.items():
        need(0 < len(data) <= allowed(name), f"file not allowed or too large: {name[:60]!r}")
    for name in REQUIRED:
        need(name in files, f"the job has no {name}")
    job, anim = json.loads(files["job.json"]), json.loads(files["anim.json"])
    need(isinstance(job, dict) and isinstance(anim, dict), "job.json and anim.json are objects")
    need(isinstance(job.get("id"), str) and JOB_ID.fullmatch(job["id"]) is not None, "bad job id")
    for key, lo, hi in (("fps", 1, 60), ("width", 64, 2160), ("height", 64, 3840), ("samples", 1, 256), ("fov", 10, 120)):
        need(number(job.get(key), lo, hi), f"{key} must be {lo} to {hi}")
    for key in ("fps", "width", "height", "samples"):
        need(isinstance(job[key], int), f"{key} must be a whole number")
    need(job["width"] % 2 == 0 and job["height"] % 2 == 0, "width and height must be even")
    color = lambda c: isinstance(c, str) and HEX.fullmatch(c) is not None
    vec = lambda v: isinstance(v, list) and len(v) == 3 and all(number(x, -1e4, 1e4) for x in v)
    need(color(job.get("world", "10303c")), "world must be six hex digits")
    lights = job.get("lights", [])
    need(isinstance(lights, list) and len(lights) <= 24, "at most 24 lights")
    for light in lights:
        need(isinstance(light, dict) and vec(light.get("pos")) and vec(light.get("aim")) and color(light.get("color"))
             and number(light.get("power"), 0, 1e5) and number(light.get("size"), .01, 100), "bad light")
    captions = job.get("captions", [])
    need(isinstance(captions, list) and len(captions) <= 30, "at most 30 captions")
    for cap in captions:
        need(isinstance(cap, dict) and cap.get("file") in files and CAPTION.fullmatch(cap["file"]) is not None
             and number(cap.get("from"), -10, 60) and number(cap.get("to"), .5, 60)
             and cap["to"] - cap["from"] >= .5, "bad caption")
    frames = anim.get("frames")
    need(isinstance(frames, list) and 0 < len(frames) <= MAX_FRAMES, f"anim.json holds 1 to {MAX_FRAMES} frames")
    for f in frames:
        need(isinstance(f, dict) and vec(f.get("cam")) and vec(f.get("tgt")), "each frame has cam and tgt")
        need(all(isinstance(f.get(key, {}), dict) for key in ("move", "spin", "glow")), "move, spin and glow are objects")
        need(all(vec(v) for v in f.get("move", {}).values()), "move holds positions")
        for key in ("spin", "glow"):
            need(all(number(v, -1e6, 1e6) for v in f.get(key, {}).values()), f"{key} holds numbers")
    check_glb(files["scene.glb"])
    return {"job": job, "anim": anim}
