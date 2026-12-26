#!/usr/bin/env python3
"""Test the guest inventory overlay offline (PET-898).

    python3 scripts/test-lab-guest-inventory.py

It proves, with a fake inventory and a fake cluster guest list: a guest gets its node's address
and its VMID, and every refusal (a node group, a name with no VMID, an unlisted, stopped or QEMU
guest, an empty list) stops the run with a message and exit 2. Prints `ok` or `FAIL` per case.
"""
import importlib.util
import pathlib
import sys

spec = importlib.util.spec_from_file_location(
    "lgi", pathlib.Path(__file__).resolve().parent / "lab-guest-inventory.py")
lgi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lgi)

INV = {
    "proxmox": {"hosts": ["pve02"]},
    "pve_new": {"hosts": ["pve03"]},
    "runner": {"hosts": ["runner-233", "runner-232"]},
    "odd": {"hosts": ["pete-pi"]},
    "wrap": {"children": ["runner"]},
    "_meta": {"hostvars": {"pve02": {"ansible_host": "10.0.0.2"}, "pve03": {"ansible_host": "10.0.0.3"}}},
}
LIVE = [
    {"vmid": 233, "node": "pve02", "status": "running", "type": "lxc"},
    {"vmid": 232, "node": "pve03", "status": "running", "type": "lxc"},
]
fails = 0


def check(name, cond):
    global fails
    print(("ok " if cond else "FAIL ") + name)
    fails += 0 if cond else 1


def refused(groups, live=LIVE, inv=INV):
    try:
        lgi.build(inv, groups, live, "/k")
    except SystemExit as e:
        return e.code == 2
    return False


ov, read = lgi.build(INV, ["wrap"], LIVE, "/k")
h = ov["all"]["hosts"]
check("child group resolves to both runners", read == 2 and set(h) == {"runner-232", "runner-233"})
check("guest gets its own node's address", h["runner-233"]["ansible_host"] == "10.0.0.2" and h["runner-232"]["ansible_host"] == "10.0.0.3")
check("guest gets its VMID and the pct connection",
      h["runner-233"]["proxmox_vmid"] == 233 and h["runner-233"]["ansible_connection"].endswith("proxmox_pct_remote"))
check("refuses a node group", refused(["proxmox"]))
check("refuses a host with no VMID suffix", refused(["odd"]))
check("refuses an unknown group", refused(["nope"]))
check("refuses a guest the cluster does not list", refused(["runner"], live=LIVE[:1]))
check("refuses a stopped guest", refused(["runner"], live=[dict(LIVE[0], status="stopped"), LIVE[1]]))
check("refuses a QEMU guest", refused(["runner"], live=[dict(LIVE[0], type="qemu"), LIVE[1]]))
check("refuses a guest on a node with no address", refused(["runner"], live=[dict(LIVE[0], node="pve09"), LIVE[1]]))
named = [dict(LIVE[0], vmid=301, name="pete-pi")]
ov2, n2 = lgi.build(INV, ["odd"], named, "/k")
check("a name with no suffix matches the one guest that holds it", n2 == 1 and ov2["all"]["hosts"]["pete-pi"]["proxmox_vmid"] == 301)
check("refuses a name two guests hold", refused(["odd"], live=named + [dict(named[0], vmid=302)]))
stopped = [dict(LIVE[0], status="stopped"), LIVE[1]]
ov3, n3 = lgi.build(INV, ["runner?"], stopped, "/k")
check("an optional group marks a stopped guest and gives it no connection",
      n3 == 2 and ov3["all"]["hosts"]["runner-233"] == {"lab_guest_stopped": True})
check("a guest also in a required group still refuses", refused(["runner?", "wrap"], live=stopped))
check("an optional group still refuses an unlisted guest", refused(["runner?"], live=LIVE[:1]))
ov4, n4 = lgi.build(INV, ["wrap", "odd~"], LIVE, "/k")
check("a '~' group gets no connection and needs no live guest",
      n4 == 3 and ov4["all"]["hosts"]["pete-pi"] == {"lab_no_session": True})
check("refuses a '~' group that names a guest", refused(["runner", "runner~"]))
check("refuses a '~' group that is not in the inventory", refused(["wrap", "nope~"]))
sys.exit(1 if fails else 0)
