#!/usr/bin/env python3
"""lab-node-reads: the fixed reads behind lab_probe capacity, backups, gpu, failed_units and unit_state (PET-1356).

    ssh <node> "python3 - <mode> [vmid]" < scripts/lab-node-reads.py

scripts/lab-probe.sh sends this file to a Proxmox node on stdin. Every command is fixed here. The one
value a caller supplies is a VMID for unit_state, and it must be a key of UNITS. It prints numbers,
states and unit names, never a journal line, because the run log is public. Every mode ends with a
line that says what was examined, and a read that fails exits 1.

Exit codes: 0 read, 1 a read failed, 2 refused, 3 this node does not run the guest (unit_state).
"""
import json
import subprocess
import sys
import time

# One row per guest: the units unit_state reads there. A unit a guest does not have prints as not-found.
UNITS = {
    "223": ["vault"],
    "225": ["barrier"],
    "231": ["postgresql"],
    "236": ["plexmediaserver"],
    "237": ["pete-bot", "lab-agent", "llm-gateway", "mtrace", "alloy"],
    "240": ["prometheus", "grafana-server", "loki"],
    "245": ["minio"],
    "246": ["ollama", "whisper"],
    "252": ["ollama"],
    "253": ["hippocampus"],
    "254": ["medulla", "medulla-dagster", "clickhouse-server", "kafka"],
}


class Unread(Exception):
    pass


def run(argv, timeout=60):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Unread("%s: %s" % (argv[0], type(e).__name__))
    return p.returncode, p.stdout


def must(argv):
    rc, out = run(argv)
    if rc != 0:
        raise Unread("%s exited %d" % (" ".join(argv[:3]), rc))
    return out


def pvesh(path, *extra):
    try:
        return json.loads(must(["pvesh", "get", path, *extra, "--output-format", "json"]))
    except ValueError:
        raise Unread("pvesh %s returned no JSON" % path)


def clean(v, n=60):
    return "".join(c if c.isalnum() or c in "@._-\\" else "?" for c in str(v))[:n]


def pct_of(used, total):
    return "%d%%" % (100 * used // total) if total else "?"


def capacity():
    rows = pvesh("/cluster/resources")
    nodes = sorted((r for r in rows if r.get("type") == "node"), key=lambda r: r.get("node", ""))
    guests = sorted((r for r in rows if r.get("type") == "lxc"), key=lambda r: int(r.get("vmid", 0)))
    stores = sorted((r for r in rows if r.get("type") == "storage"), key=lambda r: (r.get("node", ""), r.get("storage", "")))
    if not nodes or not guests:
        raise Unread("/cluster/resources listed %d nodes and %d containers" % (len(nodes), len(guests)))
    for r in nodes:
        print("node %s: %s root=%s of %.0fGiB mem=%s of %.0fGiB" % (
            clean(r.get("node")), clean(r.get("status")), pct_of(r.get("disk", 0), r.get("maxdisk", 0)),
            r.get("maxdisk", 0) / 2**30, pct_of(r.get("mem", 0), r.get("maxmem", 0)), r.get("maxmem", 0) / 2**30))
    for r in stores:
        print("storage %s/%s: %s used=%s of %.0fGiB" % (
            clean(r.get("node")), clean(r.get("storage")), clean(r.get("status")),
            pct_of(r.get("disk", 0), r.get("maxdisk", 0)), r.get("maxdisk", 0) / 2**30))
    running = 0
    for r in guests:
        if r.get("status") != "running":
            print("ct %d on %s: %s" % (int(r["vmid"]), clean(r.get("node")), clean(r.get("status"))))
            continue
        running += 1
        print("ct %d on %s: disk=%s of %.1fGiB mem=%s of %.1fGiB" % (
            int(r["vmid"]), clean(r.get("node")), pct_of(r.get("disk", 0), r.get("maxdisk", 0)),
            r.get("maxdisk", 0) / 2**30, pct_of(r.get("mem", 0), r.get("maxmem", 0)), r.get("maxmem", 0) / 2**30))
    print("probe capacity: read %d nodes, %d storages, %d containers (%d running)" % (len(nodes), len(stores), len(guests), running))


def backups():
    rows = pvesh("/cluster/resources", "--type", "vm")
    guests = sorted(int(r["vmid"]) for r in rows if "vmid" in r and not r.get("template"))
    nodes = sorted(clean(r.get("node")) for r in pvesh("/cluster/resources", "--type", "node") if r.get("status") == "online")
    if not guests or not nodes:
        raise Unread("the cluster listed %d guests and %d online nodes" % (len(guests), len(nodes)))
    newest, seen, stores, unread = {}, set(), set(), []
    for node in nodes:
        for s in pvesh("/nodes/%s/storage" % node, "--content", "backup"):
            name = clean(s.get("storage"))
            if not s.get("active"):
                unread.append("%s/%s" % (node, name))
                continue
            stores.add((node, name))
            for f in pvesh("/nodes/%s/storage/%s/content" % (node, name), "--content", "backup"):
                key = f.get("volid"), f.get("ctime")
                if key in seen or "vmid" not in f:
                    continue
                seen.add(key)
                v = int(f["vmid"])
                if v not in newest or f.get("ctime", 0) > newest[v][0]:
                    newest[v] = (f.get("ctime", 0), f.get("size", 0), name)
    now = time.time()
    for v in guests:
        if v not in newest:
            print("guest %d: no backup found" % v)
            continue
        ctime, size, name = newest[v]
        print("guest %d: newest %.1fh old, %.2fGiB, on %s" % (v, (now - ctime) / 3600, size / 2**30, name))
    for u in unread:
        print("storage %s: not active, so not read" % u)
    print("probe backups: read %d backup files from %d storage views, %d of %d guests have one, %d storage views not read" % (
        len(seen), len(stores), sum(1 for v in guests if v in newest), len(guests), len(unread)))
    if not seen:
        raise Unread("no backup file was read")


def gpu():
    node = clean(must(["hostname"]).strip())
    rc, _ = run(["sh", "-c", "command -v nvidia-smi"])
    if rc != 0:
        print("probe gpu: %s has no nvidia-smi, 0 GPUs read" % node)
        return
    out = must(["nvidia-smi", "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                "--format=csv,noheader,nounits"])
    lines = [ln for ln in out.splitlines() if ln.strip()]
    for ln in lines:
        f = [x.strip() for x in ln.split(",")]
        if len(f) != 6:
            raise Unread("nvidia-smi printed an unexpected line on %s" % node)
        print("gpu %s/%s %s: util=%s%% mem=%s/%sMiB temp=%sC" % (node, clean(f[0]), clean(f[1].replace(" ", "-")), *[clean(x) for x in f[2:]]))
    if not lines:
        raise Unread("nvidia-smi listed no GPU on %s" % node)
    print("probe gpu: read %d GPUs on %s" % (len(lines), node))


def running_containers():
    lines = must(["pct", "list"]).splitlines()[1:]
    return [ln.split()[0] for ln in lines if ln.split()[1:2] == ["running"]]


def failed_units():
    node = clean(must(["hostname"]).strip())
    targets = [("node %s" % node, [])] + [("ct %s" % v, ["pct", "exec", v, "--"]) for v in running_containers() if v.isdigit()]
    failed = unread = 0
    for label, prefix in targets:
        try:
            rc, out = run(prefix + ["systemctl", "list-units", "--state=failed", "--plain", "--no-legend", "--no-pager"], 30)
        except Unread:
            rc, out = 1, ""
        if rc != 0:
            # An Alpine guest has no systemd. It is counted, never read as healthy.
            print("%s: not read (systemctl exited %d)" % (label, rc))
            unread += 1
            continue
        names = [clean(ln.split()[0]) for ln in out.splitlines() if ln.split()]
        failed += len(names)
        if names:
            print("%s: %d failed: %s" % (label, len(names), " ".join(names[:10])))
    print("probe failed_units: read %d of %d systems on %s, %d failed units" % (len(targets) - unread, len(targets), node, failed))
    if unread == len(targets):
        raise Unread("no system answered on %s" % node)


def unit_state(vmid):
    if vmid not in running_containers():
        return 3
    base = ["pct", "exec", vmid, "--"]
    for unit in UNITS[vmid]:
        out = must(base + ["systemctl", "show", unit, "-p", "LoadState", "-p", "ActiveState", "-p", "SubState",
                           "-p", "NRestarts", "--no-pager"])
        d = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
        if "ActiveState" not in d:
            raise Unread("no ActiveState for %s in CT %s" % (unit, vmid))
        errors = must(base + ["journalctl", "-u", unit, "--since", "-24h", "-p", "err", "-o", "cat", "-q", "--no-pager"])
        print("ct %s %s: load=%s active=%s sub=%s restarts=%s error_lines_24h=%d" % (
            vmid, unit, clean(d.get("LoadState")), clean(d.get("ActiveState")), clean(d.get("SubState")),
            clean(d.get("NRestarts")), len(errors.splitlines())))
    print("probe unit_state: read %d units in CT %s" % (len(UNITS[vmid]), vmid))
    return 0


def main(argv):
    modes = {"capacity": capacity, "backups": backups, "gpu": gpu, "failed_units": failed_units}
    try:
        if len(argv) == 1 and argv[0] in modes:
            modes[argv[0]]()
            return 0
        if len(argv) == 2 and argv[0] == "unit_state" and argv[1] in UNITS:
            return unit_state(argv[1])
    except Unread as e:
        print("FAILED: %s" % e, file=sys.stderr)
        return 1
    print("REFUSED: lab-node-reads takes capacity, backups, gpu, failed_units or unit_state <%s>" % "|".join(UNITS), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
