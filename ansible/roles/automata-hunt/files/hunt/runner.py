"""The nightly loop: sample rules, screen, hunt ships, append results, yield the GPU."""
import argparse
import hashlib
import json
import os
import random
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

from . import catalogue, rules, score
from .sim import step  # noqa: F401  (keeps the import surface obvious)


MAX_DRAWS_PER_BATCH = 20_000


def in_shard(rule_id, shard, n_shards):
    """Shards split the rule space by a hash of the rule id, so two cards never test the same rule.

    The id itself is a bad key: no sampled rule births from an empty field, so bit 0 of every id is
    0 and every id is even. A hash spreads rules evenly for any N.
    """
    h = int.from_bytes(hashlib.sha256(rule_id.encode()).digest()[:8], "big")
    return h % n_shards == shard


def parse_shard(text):
    i, n = text.split("/")
    i, n = int(i), int(n)
    if not 0 <= i < n:
        raise SystemExit(f"::error::hunt: --shard {text} needs 0 <= I < N")
    return i, n


def get_xp(backend, device):
    if backend in ("auto", "cupy"):
        try:
            import cupy as cp
            cp.cuda.Device(device).use()
            return cp, "cupy"
        except Exception as e:  # noqa: BLE001
            if backend == "cupy":
                raise SystemExit(f"::error::hunt: cupy backend asked for but unusable: {e}")
    return np, "numpy"


class Yielder:
    """Pause while another job uses the card. Qwen (Ollama) and Blender win; the hunt waits.

    Checks, in order: a pause file, a Blender process on the card, free VRAM under `min_free_mb`
    (a loaded Qwen model fills the card; the hunt's own context is about 300 MB of what is used),
    and GPU utilisation at or above `busy_pct` in at least 2 of `SAMPLES` samples taken `SAMPLE_GAP` seconds
    apart while this process is idle. A "gpu busy" reading is checked a second time after `SETTLE` seconds, so
    the tail of the hunt's own batch does not pause it. A short Qwen call lasts a second or two, so a window of about three
    seconds catches the bursts that three samples 0.4 s apart missed (2026-12-22, laptop).
    """

    SAMPLES = 12
    SAMPLE_GAP = 0.25
    MIN_HITS = 2
    SETTLE = 3.0  # seconds to wait before a second look at a "gpu busy" reading

    def __init__(self, device, busy_pct=25, pause_file=None, enabled=True, min_free_mb=900):
        # `device` is what nvidia-smi --id accepts: an index or a GPU UUID.
        self.device, self.busy_pct, self.enabled, self.min_free_mb = device, busy_pct, enabled, min_free_mb
        self.pause_file = pause_file or os.path.join(tempfile.gettempdir(), "automata-hunt.pause")
        self.paused_s = 0.0
        self.pauses = 0

    def _smi(self, *args):
        try:
            return subprocess.run(["nvidia-smi", f"--id={self.device}", *args], capture_output=True,
                                  text=True, timeout=10).stdout
        except Exception:  # noqa: BLE001
            return None

    def busy_reason(self):
        if os.path.exists(self.pause_file):
            return "pause file"
        apps = self._smi("--query-compute-apps=process_name", "--format=csv,noheader") or ""
        if "blender" in apps.lower():
            return "blender on the card"
        free = self._smi("--query-gpu=memory.free", "--format=csv,noheader,nounits")
        if free and free.strip().split("\n")[0].strip().isdigit() and int(free.strip().split("\n")[0]) < self.min_free_mb:
            return f"low free VRAM ({free.strip().splitlines()[0]} MB < {self.min_free_mb} MB): a model holds the card"
        hits = 0
        for _ in range(self.SAMPLES):
            out = self._smi("--query-gpu=utilization.gpu", "--format=csv,noheader,nounits")
            if out is None:
                return None  # no nvidia-smi: cannot tell, so do not block
            if out.strip().split("\n")[0].strip().isdigit() and int(out.strip().split("\n")[0]) >= self.busy_pct:
                hits += 1
            time.sleep(self.SAMPLE_GAP)
        return f"gpu busy ({hits}/{self.SAMPLES} samples >= {self.busy_pct}%)" if hits >= self.MIN_HITS else None

    def wait(self, log, deadline=None, poll=20):
        """Block while the card is busy. Return False when the run deadline passes first."""
        if not self.enabled:
            return True
        t0 = time.time()
        reason = self.busy_reason()
        if reason and reason.startswith("gpu busy"):
            # Right after a batch, utilisation still holds the hunt's own tail (1660 Super,
            # 2026-12-24: 709 pauses for 709 batches). Look again after a settle: work that is
            # not ours is still there, and our own tail is gone.
            time.sleep(self.SETTLE)
            reason = self.busy_reason()
        if reason:
            self.pauses += 1
            log(f"yield: paused, {reason}")
            while reason:
                if deadline is not None and time.time() >= deadline:
                    self.paused_s += time.time() - t0
                    log("yield: run deadline passed while paused")
                    return False
                time.sleep(poll)
                reason = self.busy_reason()
            self.paused_s += time.time() - t0
            log(f"yield: resumed after {time.time() - t0:.0f}s")
        return deadline is None or time.time() < deadline


_KNOWN_CACHE = {}


def known_in(shape, key):
    ck = (shape.tobytes(), shape.shape, key)
    if ck not in _KNOWN_CACHE:
        _KNOWN_CACHE[ck] = catalogue.ship_known_in(shape, *key)
    return _KNOWN_CACHE[ck]


def ship_record(key, count, example):
    """One ship entry. The key groups rotations; the shown move is the example's own."""
    shape, (_, (dy, dx)) = example
    return {"period": key[0], "dy": dy, "dx": dx, "count": count, "shape": shape.tolist(),
            "sid": key[3], "known_in": known_in(shape, (key[0], abs(dy), abs(dx)))}


def rule_score(rec):
    novel = sum(1 for sh in rec["ships"] if not sh["known_in"])
    known = len(rec["ships"]) - novel
    hits = sum(s["count"] for s in rec["ships"])
    s = 5 * novel + 1 * known + 2 * np.log1p(hits) + min(rec["long_life"], 250) / 50
    s += 2 if rec["screen_ok"] else 0
    s += 1.5 if rec["growers"] and rec["growers"] < rec["seeds_run"] else 0
    return round(float(s), 3)


def write_digest(results, path, stats, top=25):
    """A small file a host can commit: the run's counts and its best records."""
    recs = [json.loads(line) for line in Path(results).read_text().splitlines()]
    recs.sort(key=lambda r: -r["score"])
    keep = [r for r in recs if r["ships"]][:top] + [r for r in recs if not r["ships"]][:5]
    Path(path).write_text(json.dumps({"stats": stats, "records_read": len(recs), "records": keep}))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default="out")
    ap.add_argument("--minutes", type=float, default=60)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--device", type=int, default=0)
    ap.add_argument("--backend", default="auto", choices=["auto", "numpy", "cupy"])
    ap.add_argument("--batch", type=int, default=32)
    ap.add_argument("--k", type=int, default=32, help="seeds per rule")
    ap.add_argument("--no-yield", action="store_true", help="skip the GPU busy check (tests)")
    ap.add_argument("--vram-mb", type=int, default=1500, help="cap on the card memory this job holds")
    ap.add_argument("--shard", default="0/1", help="I/N: this process tests the rules whose id hashes to I of N")
    ap.add_argument("--pause-file", default=None, help="stop at the next batch while this file exists")
    ap.add_argument("--gpu-id", default=None, help="what nvidia-smi --id takes for this card: an index or a UUID "
                    "(default: --device). Use the UUID when CUDA_VISIBLE_DEVICES renumbers the card.")
    ap.add_argument("--busy-pct", type=int, default=25, help="pause while the card is at least this busy")
    ap.add_argument("--min-free-mb", type=int, default=900, help="pause while the card has less free VRAM")
    ap.add_argument("--max-batches", type=int, default=0)
    a = ap.parse_args(argv)

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    shard, n_shards = parse_shard(a.shard)
    xp, backend = get_xp(a.backend, a.device)
    if backend == "cupy":
        xp.get_default_memory_pool().set_limit(size=a.vram_mb * 1024 * 1024)
    seed = a.seed if a.seed is not None else int(time.time())
    rng_py, rng_np = random.Random(seed), np.random.default_rng(seed)
    results = out / "results.jsonl"
    seen = set()
    if results.exists():
        for line in results.read_text().splitlines():
            seen.add(json.loads(line)["id"])

    def log(msg):
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

    y = Yielder(a.gpu_id or a.device, pause_file=a.pause_file, enabled=not a.no_yield, min_free_mb=a.min_free_mb,
                busy_pct=a.busy_pct)
    log(f"hunt: backend {backend}, device {a.device}, shard {shard}/{n_shards}, seed {seed}, {len(seen)} rules already done")
    t_end = time.time() + a.minutes * 60
    n_rules = n_ships = batches = 0
    while time.time() < t_end and (not a.max_batches or batches < a.max_batches):
        if not y.wait(log, t_end):
            break
        bits_list = []
        draws = 0
        while len(bits_list) < a.batch:
            draws += 1
            if draws > MAX_DRAWS_PER_BATCH:
                log(f"::error::hunt: drew {draws} rules and none more than {len(bits_list)} fit shard {shard}/{n_shards}")
                return 2
            b = rules.sample(rng_py)
            rid = rules.rule_id(b)
            if rid not in seen and in_shard(rid, shard, n_shards):
                seen.add(rid)
                bits_list.append(b)
        tables = xp.asarray(np.stack([rules.expand(b) for b in bits_list]))
        scr = score.screen(rng_np, tables, xp)
        ships = score.hunt_ships(rng_np, tables, xp, k=a.k)
        with results.open("a") as f:
            for i, b in enumerate(bits_list):
                s = ships[i]
                st, detail = catalogue.status(b)
                rec = {
                    "id": rules.rule_id(b), "bs": rules.to_bs(b), "status": st, "detail": detail,
                    "density": round(float(scr["density"][i]), 4), "activity": round(float(scr["activity"][i]), 5),
                    "screen_ok": bool(scr["ok"][i]), "seeds_run": s["seeds_run"],
                    "long_life": s["long_life"], "long_life_seeds": s["long_life_seeds"],
                    "growers": s["growers"], "unsettled": s["unsettled_seeds"],
                    "ships": [ship_record(k, c, s["examples"][k]) for k, c in s["ships"].items()],
                }
                rec["score"] = rule_score(rec)
                f.write(json.dumps(rec) + "\n")
                n_ships += bool(rec["ships"])
        n_rules += len(bits_list)
        batches += 1
        if backend == "cupy":  # hand the card memory back between batches so a Qwen model can load
            xp.get_default_memory_pool().free_all_blocks()
        if batches % 10 == 0:
            log(f"hunt: {n_rules} rules read, {n_ships} with a lone ship, {y.pauses} yields ({y.paused_s:.0f}s paused)")
    log(f"hunt: read {n_rules} rules in {batches} batches; {n_ships} with a lone ship; "
        f"{y.pauses} yields ({y.paused_s:.0f}s paused)")
    stats = {"device": a.device, "shard": f"{shard}/{n_shards}", "backend": backend, "seed": seed, "rules": n_rules, "with_ship": n_ships,
             "yields": y.pauses, "paused_s": round(y.paused_s), "minutes": a.minutes,
             "finished": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if results.exists() and results.stat().st_size:
        write_digest(results, out / f"digest-gpu{a.device}.json", stats)
    if n_rules == 0:
        log("::error:: hunt examined 0 rules")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
