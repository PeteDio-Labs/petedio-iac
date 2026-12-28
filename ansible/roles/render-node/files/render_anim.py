"""Render one checked animation job with Cycles: the camera, the moving parts, the captions, one MP4.

    blender -b --factory-startup --python-exit-code 2 -P render_anim.py -- <job dir> <out dir> [--cpu] [--frames 0,9] [--scale 50]

The job format is in ../README.md, and `anim_job.check` is the gate: this script refuses what it refuses.
Exits non-zero if it renders nothing, or finds no GPU without --cpu.
"""
import argparse, http.client, json, math, shutil, subprocess, sys, time
from pathlib import Path
import bpy
from mathutils import Vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
import anim_job  # noqa: E402
import farm_client  # noqa: E402
from assemble import assemble  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("job_dir")
ap.add_argument("out")
ap.add_argument("--frames")
ap.add_argument("--scale", type=int, default=100)
ap.add_argument("--cpu", action="store_true")
ap.add_argument("--farm", help="share the frames: render only those this card claims, and send each one there")
ap.add_argument("--lane")
ap.add_argument("--ollama")
ap.add_argument("--key", help="the farm's id for this job")
ap.add_argument("--source", help="the address farm calls leave from")
args = ap.parse_args(sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else sys.argv[1:])
HERE = Path(args.job_dir).resolve()
checked = anim_job.check({p.name: p.read_bytes() for p in HERE.iterdir() if p.is_file() and not p.is_symlink()})
job, anim = checked["job"], checked["anim"]
out = Path(args.out).resolve()
(out / "frames").mkdir(parents=True, exist_ok=True)

bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
bpy.ops.import_scene.gltf(filepath=str(HERE / "scene.glb"))
conv = lambda p: Vector((p[0], -p[2], p[1]))  # three.js Y-up to Blender Z-up


def linear(hexs):
    return [((c / 255 + .055) / 1.055) ** 2.4 if c > 10 else c / 3294.6 for c in bytes.fromhex(hexs)] + [1]


def emission(mat, color, strength, image=None):
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    em, end = nt.nodes.new("ShaderNodeEmission"), nt.nodes.new("ShaderNodeOutputMaterial")
    em.inputs["Color"].default_value = color
    em.inputs["Strength"].default_value = strength
    if image:
        tex = nt.nodes.new("ShaderNodeTexImage")
        tex.image = image
        nt.links.new(tex.outputs["Color"], em.inputs["Color"])
    nt.links.new(em.outputs[0], end.inputs[0])
    return em


glows = {}
for mat in list(bpy.data.materials):
    nodes = mat.node_tree.nodes if mat.node_tree else []
    image = next((n.image for n in nodes if n.type == "TEX_IMAGE"), None)
    bsdf = next((n for n in nodes if n.type == "BSDF_PRINCIPLED"), None)
    if mat.name.startswith("glow_"):
        _, hexs, k, _ = mat.name.split("_")
        glows[mat.name] = (emission(mat, linear(hexs), float(k) * .9), float(k) * .9)
    elif image:
        emission(mat, (1, 1, 1, 1), 1.0, image)
    elif bsdf:
        metal = bsdf.inputs["Metallic"].default_value
        base = bsdf.inputs["Base Color"].default_value
        if metal > .5:  # brushed steel and heat sinks: let them mirror the lights
            bsdf.inputs["Metallic"].default_value = .95
            bsdf.inputs["Roughness"].default_value = .22
        elif metal < .05 and base[2] < .1:  # floor and boards: a polished surface
            bsdf.inputs["Roughness"].default_value = .18 if base[1] < .08 else .32
        else:
            bsdf.inputs["Roughness"].default_value = .32

world = bpy.data.worlds.new("w")
scene.world = world
world.use_nodes = True
bg = world.node_tree.nodes["Background"]
bg.inputs["Color"].default_value = linear(job.get("world", "10303c"))
bg.inputs["Strength"].default_value = .7


for i, light in enumerate(job.get("lights", [])):
    lamp = bpy.data.lights.new(f"l{i}", "AREA")
    lamp.energy, lamp.size, lamp.color = light["power"], light["size"], linear(light["color"])[:3]
    o = bpy.data.objects.new(f"l{i}", lamp)
    o.location = conv(light["pos"])
    o.rotation_euler = (conv(light["aim"]) - o.location).to_track_quat("-Z", "Y").to_euler()
    scene.collection.objects.link(o)

cam_data = bpy.data.cameras.new("cam")
cam_data.sensor_fit = "VERTICAL"
cam_data.angle_y = math.radians(job["fov"])
cam_data.clip_start = .1
cam = bpy.data.objects.new("cam", cam_data)
scene.collection.objects.link(cam)
scene.camera = cam

names = {key: {n for f in anim["frames"] for n in f.get(key, {})} for key in ("move", "spin", "glow")}
missing = sorted(n for group in names.values() for n in group if n not in bpy.data.objects)
if missing:
    sys.exit(f"anim.json names {len(missing)} objects that scene.glb lacks, such as {missing[0][:40]!r}")
for n in names["spin"]:
    bpy.data.objects[n].rotation_mode = "XYZ"

scene.render.engine = "CYCLES"
c = scene.cycles
c.samples, c.use_denoising, c.use_adaptive_sampling = job["samples"], True, True
c.max_bounces = 6
c.sample_clamp_indirect = 8
scene.render.resolution_x, scene.render.resolution_y = job["width"], job["height"]
scene.render.resolution_percentage = args.scale
scene.render.use_persistent_data = True
scene.render.image_settings.file_format = "JPEG"
scene.render.image_settings.quality = 94
scene.view_settings.view_transform = "AgX"
scene.view_settings.look = "AgX - Medium High Contrast"
scene.view_settings.exposure = .25

if args.cpu:
    device = "CPU"
else:
    prefs = bpy.context.preferences.addons["cycles"].preferences
    prefs.compute_device_type = "OPTIX"
    prefs.get_devices()
    gpus = [d for d in prefs.devices if d.type == "OPTIX"]
    if not gpus:
        sys.exit("no OptiX GPU found; nothing rendered")
    for d in prefs.devices:
        d.use = d.type == "OPTIX"
    c.device, device = "GPU", ", ".join(d.name for d in gpus)
print("device:", device)

frames = [int(x) for x in args.frames.split(",")] if args.frames else range(len(anim["frames"]))
start, done = time.time(), 0


def ask(call, *a):
    """One farm call. A farm that fails ends this run with FARM_GONE, so the host tries again."""
    try:
        return call(*a)
    except (OSError, http.client.HTTPException) as e:
        print(f"the farm failed: {type(e).__name__}", flush=True)
        sys.exit(farm_client.FARM_GONE)


farm = farm_client.Client(args.farm, args.lane, args.ollama, key=args.key, source=args.source) if args.farm else None
for f in frames:
    path = out / "frames" / f"{f:04d}.jpg"
    d = anim["frames"][f]
    cam.location = conv(d["cam"])
    cam.rotation_euler = (conv(d["tgt"]) - cam.location).to_track_quat("-Z", "Y").to_euler()
    for n, p in d.get("move", {}).items():
        bpy.data.objects[n].location = conv(p)
    for n, angle in d.get("spin", {}).items():
        bpy.data.objects[n].rotation_euler.z = angle
    for n, level in d.get("glow", {}).items():
        node, strength = glows[bpy.data.objects[n].data.materials[0].name]
        node.inputs["Strength"].default_value = strength * level
    # Skip only after the moves above: a frame may leave an object where an earlier one put it.
    if farm:
        if not ask(farm.needed, f):
            continue
        if farm.busy():  # Qwen wants the card: stop between frames
            print("yielded the card to Ollama", flush=True)
            sys.exit(0)
        if not ask(farm.claim, f):
            continue
        path.unlink(missing_ok=True)
    elif path.exists() and not args.frames:
        done += 1
        continue
    part = path.with_name(f"{f:04d}.part.jpg")  # a killed render must not leave half a frame to reuse
    scene.render.filepath = str(part)
    bpy.ops.render.render(write_still=True)
    part.replace(path)
    if farm:
        ask(farm.put, f, path.read_bytes())
    done += 1
    print(f"frame {f} done, {done} frames, {time.time() - start:.0f}s", flush=True)
if farm:  # other cards render the rest, and the host encodes
    print(f"rendered {done} of {len(anim['frames'])} frames on {device}")
    sys.exit(0)
if not done:
    sys.exit("rendered 0 frames")

if not args.frames:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        sys.exit(f"{done} frames rendered; install ffmpeg and run again (frames are kept)")
    mp4 = out / "video.mp4"
    assemble(ffmpeg, job, len(anim["frames"]), out / "frames", HERE, mp4, args.scale)
    print(f"wrote {mp4} from {done} frames on {device}")
