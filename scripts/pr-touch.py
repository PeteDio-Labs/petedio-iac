#!/usr/bin/env python3
"""Say what a pull request touches, before anyone merges it.

Reads the diff between two refs as text. It runs nothing from the PR, needs no credential and
never reaches the lab, so it is a map of what the diff names, not live state. Read the live state
of the hosts it lists with the lab MCP (the full-send skill's before-read step).

Prints a Markdown report that ends with a machine-readable marker, and exit codes:
  0  report written, no flag needs a reason (or the PR body gives one)
  1  a flag needs a reason and the PR body has no `Touch-ok: <reason>` line
  2  the diff could not be read, so nothing was examined

Usage: pr-touch.py REPO --base REF --head REF [--body-file FILE]
"""
import argparse
import json
import os
import re
import subprocess
import sys

REGION = re.compile(r"\b(?:us|eu|ap|sa|ca|me|af|il|mx)-(?:east|west|north|south|central|southeast|northeast|southwest|northwest)-\d\b")
HOME_REGION = "us-east-2"
# An added line that removes or stops something. Each is a flag that needs a reason.
DESTROY = [
    (re.compile(r"^\s*removed\s*\{"), "a `removed` block (check it keeps `destroy = false`)"),
    (re.compile(r"\bterraform\s+(?:apply\s+.*-destroy|destroy)\b|\s-destroy\b"), "a Terraform destroy"),
    (re.compile(r"\bterraform\s+state\s+rm\b"), "`terraform state rm`"),
    (re.compile(r"(?:^|[\s-])(?:state|status)\s*[:=]\s*absent\b"), "an Ansible `state: absent`"),
    (re.compile(r"\bpct\s+destroy\b|\bqm\s+destroy\b"), "a guest destroy"),
    (re.compile(r"^\s*prevent_destroy\s*=\s*false"), "`prevent_destroy = false`"),
]
TOUCH_OK = re.compile(r"^\s*Touch-ok:\s*(\S.*)$", re.M | re.I)


def git(repo, *a):
    r = subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise RuntimeError(r.stderr.strip() or f"git {' '.join(a)} failed")
    return r.stdout


def playbook_hosts(repo, head):
    """Map each playbook path to its `hosts:` groups and the role names it names."""
    out = {}
    for p in git(repo, "ls-tree", "-r", "--name-only", head, "ansible/playbooks").split():
        if not p.endswith((".yml", ".yaml")):
            continue
        text = git(repo, "show", f"{head}:{p}")
        hosts = sorted(set(re.findall(r"^\s*-?\s*hosts:\s*['\"]?([\w\-\.:!&, ]+?)['\"]?\s*$", text, re.M)))
        roles = set(re.findall(r"^\s*-?\s*(?:role|name):\s*['\"]?([\w\-]+)['\"]?\s*$", text, re.M))
        out[p] = (hosts, roles)
    return out


def analyse(repo, base, head):
    names = git(repo, "diff", "--name-status", "--no-renames", f"{base}...{head}").splitlines()
    files = [(l.split("\t")[0], l.split("\t", 1)[1]) for l in names if "\t" in l]
    added, removed = {}, {}
    cur, header = None, False
    for line in git(repo, "diff", "-U0", "--no-renames", f"{base}...{head}").splitlines():
        # File headers (--- a/x, +++ b/y) sit between `diff --git` and the first `@@`. Inside a
        # hunk, a line that starts with `+++` or `---` is content, so do not read it as a header.
        if line.startswith("diff --git "):
            header, cur = True, None
        elif line.startswith("@@"):
            header = False
        elif header:
            if line.startswith("+++ b/"):
                cur = line[6:]
            elif line.startswith("--- a/") and cur is None:
                cur = line[6:]
        elif line.startswith("+") and cur:
            added.setdefault(cur, []).append(line[1:])
        elif line.startswith("-") and cur:
            removed.setdefault(cur, []).append(line[1:])

    r = {"files": len(files), "terraform": {}, "ansible": [], "hosts": set(), "workflows": [],
         "monitors": [], "scripts": [], "flags": []}
    pb = playbook_hosts(repo, head)
    for st, p in files:
        m = re.match(r"(environments/[^/]+|modules/[^/]+)/", p)
        if m and p.endswith((".tf", ".tfvars", ".hcl")):
            r["terraform"].setdefault(m.group(1), []).append(p)
            if st == "D":
                r["flags"].append((p, "a deleted Terraform file: apply destroys what it declared unless a `removed` block keeps it"))
        if p.startswith("ansible/"):
            role = re.match(r"ansible/roles/([^/]+)/", p)
            if p.startswith("ansible/playbooks/") and p in pb:
                r["ansible"].append(p); r["hosts"].update(h.strip() for hs in pb[p][0] for h in hs.split(","))
            elif role:
                for path, (hosts, roles) in pb.items():
                    if role.group(1) in roles:
                        r["ansible"].append(path); r["hosts"].update(h.strip() for hs in hosts for h in hs.split(","))
            elif p.startswith("ansible/inventory/"):
                r["hosts"].add(os.path.basename(p).split(".")[0] + " (inventory)")
        if p.startswith(".github/workflows/"):
            r["workflows"].append(p)
        if "kuma" in p.lower() or "monitor" in p.lower():
            r["monitors"].append(p)
        if p.startswith("scripts/"):
            r["scripts"].append(p)
    # A declaration deleted from a file that still exists: the plan shows the effect, but only
    # for environments/homelab, so name it here for every root.
    for p, lines in removed.items():
        if p.endswith(".tf") and not any(st == "D" and f == p for st, f in files):
            for ln in lines:
                m = re.match(r'\s*(resource|module)\s+"([^"]+)"(?:\s+"([^"]+)")?', ln)
                if m:
                    r["flags"].append((p, f"removes the `{m.group(1)}` declaration `{'.'.join(g for g in m.groups()[1:] if g)}`: apply destroys it unless a `removed` or `moved` block says otherwise"))
    for p, lines in added.items():
        if p.endswith((".md", ".txt")):
            continue
        for ln in lines:
            if ln.lstrip().startswith("#"):
                continue
            for rg in set(REGION.findall(ln)):
                if rg != HOME_REGION:
                    r["flags"].append((p, f"AWS region `{rg}`; the lab uses `{HOME_REGION}` and an SCP denies others"))
            for rx, why in DESTROY:
                if rx.search(ln):
                    r["flags"].append((p, why))
            if re.search(r"\b(?:state:\s*stopped|started\s*[:=]\s*(?:false|no)|onboot\s*=\s*false|(?:pct|qm)\s+(?:stop|shutdown)|systemctl\s+(?:stop|disable))\b", ln):
                r["flags"].append((p, "stops or disables something: confirm the target is running now"))
    r["ansible"] = sorted(set(r["ansible"]))
    r["hosts"] = sorted(h for h in r["hosts"] if h and h != "localhost")
    r["flags"] = sorted(set(r["flags"]))
    return r


def render(r, reason):
    L = ["### What this pull request touches", "",
         f"Read {r['files']} changed files as text. This is what the diff names, not live state: "
         "read the hosts below with the lab tools before you code against them.", ""]
    if r["terraform"]:
        L.append("**Terraform roots** (the plan comment lists the resources for `environments/homelab`):")
        for k, v in sorted(r["terraform"].items()):
            L.append(f"- `{k}`: {len(v)} file(s)")
        L.append("")
    if r["ansible"]:
        L.append("**Ansible playbooks affected** (matched by file and role name, so approximate):")
        L += [f"- `{p}`" for p in r["ansible"][:40]]
        L.append("")
    if r["hosts"]:
        L.append("**Inventory groups they target:** " + ", ".join(f"`{h}`" for h in r["hosts"][:40]) + "\n")
    if r["monitors"]:
        L.append("**Monitors or Kuma files changed:** " + ", ".join(f"`{p}`" for p in r["monitors"][:20]) +
                 ". Check each monitor points at a host that is up.\n")
    if r["workflows"]:
        L.append("**Workflows changed:** " + ", ".join(f"`{p}`" for p in r["workflows"][:20]) + "\n")
    if not (r["terraform"] or r["ansible"] or r["monitors"] or r["workflows"] or r["scripts"]):
        L.append("No Terraform, Ansible, monitor, workflow or script file changed.\n")
    if r["flags"]:
        L.append(f"### ⚠ {len(r['flags'])} flag(s) that need a reason")
        L += [f"- `{p}`: {why}" for p, why in r["flags"][:50]]
        if reason:
            L.append(f"\nReason from the PR body: {reason}")
        else:
            L.append("\nThis check fails until the PR body has a line `Touch-ok: <why this is intended>`.")
    else:
        L.append("No flags: no delete, stop, destroy or non-`" + HOME_REGION + "` region in the added lines.")
    data = {"files": r["files"], "terraform_roots": sorted(r["terraform"]), "playbooks": r["ansible"],
            "inventory_groups": r["hosts"], "monitors": r["monitors"],
            "flags": [{"file": p, "why": w} for p, w in r["flags"]], "reason": reason or None}
    L.append(f"\n<!-- pr-touch-json {json.dumps(data, separators=(',', ':')).replace('--', '-\\u002d')} -->")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("repo"); ap.add_argument("--base", required=True); ap.add_argument("--head", required=True)
    ap.add_argument("--body-file")
    a = ap.parse_args()
    try:
        r = analyse(a.repo, a.base, a.head)
    except RuntimeError as e:
        print(f"ERROR: could not read the diff, so nothing was examined: {e}", file=sys.stderr)
        return 2
    body = open(a.body_file).read() if a.body_file and os.path.exists(a.body_file) else ""
    m = TOUCH_OK.search(body)
    reason = m.group(1).strip()[:300] if m else ""
    print(render(r, reason))
    needs = bool(r["flags"]) and not reason
    print(f"Examined {r['files']} changed files, {len(r['flags'])} flag(s), reason {'given' if reason else 'absent'}.", file=sys.stderr)
    return 1 if needs else 0


def safe_main():
    # Exit 1 means "flags and no reason". Any crash is exit 2, so it never reads as a flag.
    try:
        return main()
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: pr-touch crashed, so nothing was examined: {type(e).__name__}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(safe_main())
