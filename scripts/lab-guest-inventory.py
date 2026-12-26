#!/usr/bin/env python3
"""lab-guest-inventory: write the inventory overlay that reaches guests through their node (PET-898).

    scripts/lab-guest-inventory.py --groups runner:vault --live live.json --key ~/.ssh/lab_runner --out overlay.yml

lab-playbook.sh runs this inside the Ansible container, after it reads the cluster's guest list
from a node. The lab-runner certificate opens root on the nodes only, so a guest is never reached
over SSH. Each guest in the named groups gets the `community.proxmox.proxmox_pct_remote`
connection instead: SSH to the guest's node as root, then `pct exec <vmid>`. The overlay sets
only connection variables, so every other variable the inventory holds for the guest still
applies, and a host variable beats the group variable that names the old SSH key.

A guest's VMID is the number after the last hyphen of its inventory name (`runner-233`), and the
live guest list must agree that the VMID is a running LXC. A name with no suffix (`sonarr`) must be
the name of exactly one live guest. A name that matches neither, a VMID
the cluster does not list, a stopped guest or a QEMU VM stops the run with a message that names
the host. Nothing is skipped quietly, because a skipped guest would show as a play that ran
on fewer hosts.

A group marked `~` holds hosts that are not guests. Each gets `lab_no_session` and no connection,
so a playbook can list it only when it reads that host some other way (PET-1329).

The script prints how many hosts it read and how many it wrote, so "wrote 0" is never a pass.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys

NODE_GROUPS = ("proxmox", "pve_new", "pve_gpu")
GROUPS_RE = re.compile(r"^[a-z0-9_]+[?~]?(:[a-z0-9_]+[?~]?)*$")
VMID_RE = re.compile(r"-(\d{3,})$")


def die(msg: str) -> None:
    print(f"REFUSED: {msg}", file=sys.stderr)
    sys.exit(2)


def members(inv: dict, group: str, seen: set[str] | None = None) -> set[str]:
    """Every host in a group and its child groups."""
    seen = seen if seen is not None else set()
    if group in seen:
        return set()
    seen.add(group)
    node = inv.get(group)
    if not isinstance(node, dict):
        die(f"group '{group}' is not in the inventory.")
    out = set(node.get("hosts", []))
    for child in node.get("children", []):
        out |= members(inv, child, seen)
    return out


def build(inv: dict, groups: list[str], live: list[dict], key: str) -> tuple[dict, int]:
    hostvars = inv.get("_meta", {}).get("hostvars", {})
    nodes: dict[str, str] = {}
    for g in NODE_GROUPS:
        if g in inv:
            for h in members(inv, g):
                addr = hostvars.get(h, {}).get("ansible_host")
                if addr:
                    nodes[h] = addr
    if not nodes:
        die("the inventory names no node address.")
    node_hosts = set(nodes)
    guests = {int(r["vmid"]): r for r in live if "vmid" in r}
    wanted: set[str] = set()
    required: set[str] = set()
    outside: set[str] = set()
    for g in groups:
        if g.endswith("~"):
            # Not a guest (a Raspberry Pi). The run holds no key for it, so the play must not open a session.
            found = members(inv, g.removesuffix("~"))
            if not found:
                die(f"group '{g}' holds no host.")
            outside |= found
            continue
        optional = g.endswith("?")
        g = g.removesuffix("?")
        if g in NODE_GROUPS:
            die(f"group '{g}' holds nodes, which an SSH certificate reaches directly.")
        found = members(inv, g)
        wanted |= found
        if not optional:
            required |= found
    if not wanted and not outside:
        die(f"groups {':'.join(groups)} hold no host.")
    hosts: dict[str, dict] = {}
    for name in sorted(outside):
        if name in node_hosts or name in wanted:
            die(f"'{name}' is a node or a guest, so it cannot be listed with '~'.")
        hosts[name] = {"lab_no_session": True}
    for name in sorted(wanted):
        if name in node_hosts:
            die(f"'{name}' is a node, not a guest.")
        m = VMID_RE.search(name)
        if m:
            vmid = int(m.group(1))
        else:
            # The media hosts are named as their guests are. Exactly one live guest must hold the name.
            named = [v for v, r in guests.items() if r.get("name") == name]
            if len(named) != 1:
                die(f"'{name}' has no VMID suffix, and {len(named)} live guests hold that name, so its guest cannot be found.")
            vmid = named[0]
        row = guests.get(vmid)
        if row is None:
            die(f"'{name}': the cluster lists no guest {vmid}.")
        if row.get("type") != "lxc":
            die(f"'{name}': guest {vmid} is type '{row.get('type')}', and pct exec reaches containers only.")
        if row.get("status") != "running" and name not in required:
            # An optional group: say so to the play, which refuses to open a session on it.
            hosts[name] = {"lab_guest_stopped": True}
            continue
        if row.get("status") != "running":
            die(f"'{name}': guest {vmid} is {row.get('status')}, not running.")
        node = row.get("node")
        if node not in nodes:
            die(f"'{name}': guest {vmid} sits on '{node}', which the inventory has no address for.")
        hosts[name] = {
            "ansible_connection": "community.proxmox.proxmox_pct_remote",
            "ansible_host": nodes[node],
            "ansible_user": "root",
            "ansible_ssh_private_key_file": key,
            "proxmox_vmid": vmid,
        }
    return {"all": {"hosts": hosts}}, len(wanted) + len(outside)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--groups", required=True)
    ap.add_argument("--live", required=True, help="JSON from pvesh get /cluster/resources --type vm")
    ap.add_argument("--key", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--inventory", help="read this ansible-inventory --list JSON instead of running it")
    a = ap.parse_args()
    if not GROUPS_RE.match(a.groups):
        die(f"'{a.groups}' is not a colon-separated list of group names.")
    if a.inventory:
        inv = json.load(open(a.inventory))
    else:
        r = subprocess.run(["ansible-inventory", "-i", "inventory/", "--list"],
                           capture_output=True, text=True, check=False)
        if r.returncode != 0:
            die(f"ansible-inventory failed: {r.stderr.strip()[:300]}")
        inv = json.loads(r.stdout)
    live = json.load(open(a.live))
    if not isinstance(live, list) or not live:
        die("the live guest list is empty, so no guest can be matched.")
    overlay, read = build(inv, a.groups.split(":"), live, a.key)
    import yaml  # noqa: PLC0415 - the container has PyYAML; a bare runner only imports the module for tests

    with open(a.out, "w") as f:
        yaml.safe_dump(overlay, f, default_flow_style=False)
    wrote = len(overlay["all"]["hosts"])
    print(f"lab-guest-inventory: read {len(live)} live guests and {read} inventory hosts; wrote {wrote} host entries")
    if wrote != read:
        die("wrote fewer connections than hosts read.")


if __name__ == "__main__":
    main()
