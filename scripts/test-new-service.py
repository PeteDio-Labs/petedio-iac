#!/usr/bin/env python3
"""Test scripts/new-service.py against a copy of this repo's real files.

Each case runs the scaffold in a temp copy of environments/homelab, ansible/inventory and the
lxc-features role, so an anchor that drifts in the real files fails here and not at the next
service. It prints what it examined and exits non-zero when a case does not hold.

Run:  python3 scripts/test-new-service.py
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
SCRIPT = os.path.join(HERE, "new-service.py")
COPY = ["environments/homelab", "ansible/inventory", "ansible/roles/lxc-features", "secrets"]
COPY_FILES = ["scripts/lab-playbooks.txt", "scripts/vault-config-guard.py"]
fails = []
checks = 0


def check(cond, label):
    global checks
    checks += 1
    print("  %s %s" % ("ok  " if cond else "FAIL", label))
    if not cond:
        fails.append(label)


def fresh():
    root = tempfile.mkdtemp(prefix="new-service-test-")
    for rel in COPY:
        shutil.copytree(os.path.join(REPO, rel), os.path.join(root, rel),
                        ignore=shutil.ignore_patterns(".terraform", "*.tfstate*"))
    for rel in COPY_FILES:
        os.makedirs(os.path.dirname(os.path.join(root, rel)), exist_ok=True)
        shutil.copy(os.path.join(REPO, rel), os.path.join(root, rel))
    return root


def run(root, *args):
    env = dict(os.environ, PETEDIO_VAULT="/nonexistent")
    args = list(args) + ([] if "--teardown" in args else ["--no-vault"])
    p = subprocess.run([sys.executable, "-I", SCRIPT, "--root", root] + list(args), capture_output=True, text=True, env=env)
    return p.returncode, p.stdout, p.stderr


def snapshot(root):
    out = {}
    for d, _, fs in os.walk(root):
        for f in fs:
            p = os.path.join(d, f)
            with open(p, encoding="utf-8", errors="replace") as fh:
                out[os.path.relpath(p, root)] = fh.read()
    return out


def free_vmid(root):
    used = set()
    for d, _, fs in os.walk(root):
        for f in fs:
            with open(os.path.join(d, f), encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            used.update(int(n) for n in re.findall(r"192\.168\.50\.(\d+)\b", text))
            used.update(int(n) for n in re.findall(r'^\s*"(\d+)"\s*:', text, re.M))
            used.update(int(n) for n in re.findall(r"vm_id\s*=\s*(\d+)\b", text))
    for n in range(250, 1, -1):
        if n not in used:
            return n
    raise SystemExit("no free VMID in the copy")


root = fresh()
vmid = free_vmid(root)
print("case: dry run writes nothing (VMID %d)" % vmid)
before = snapshot(root)
rc, out, err = run(root, "demo-svc", "--vmid", str(vmid), "--route", "demo.pdlab.dev", "--dry-run")
check(rc == 0 and "would write" in out, "dry run exits 0 and says what it would write")
check(snapshot(root) == before, "dry run changed no file")

print("case: a real run")
rc, out, err = run(root, "demo-svc", "--vmid", str(vmid), "--route", "demo.pdlab.dev", "--port", "9000",
                   "--health-flag", "db", "--health-flag", "vault", "--pet", "PET-9999", "--description", "Demo service")
check(rc == 0, "exits 0 (stderr: %s)" % err.strip()[:120])
after = snapshot(root)
added = sorted(set(after) - set(before))
check(len(added) == 8, "adds 8 files (added %d)" % len(added))
tf = after.get("environments/homelab/demo_svc.tf", "")
check('vm_id        = %d' % vmid in tf and 'hostname     = "demo-svc-%d"' % vmid in tf, "module has the VMID and hostname")
check('target_node      = "pve03"' in tf and 'datastore_id     = "local"' in tf and "13.6-1" in tf, "pve03 gets local and template 13.6-1")
check("(PET-9999)" in tf, "module names the PET item")
check("module.demo_svc.vm_id" in after["environments/homelab/pool.tf"], "pool.tf lists the module")
check('"%d": { nesting: "1" }' % vmid in after["ansible/roles/lxc-features/defaults/main.yml"], "features map declares the VMID")
routes = after["environments/homelab/cloudflare-routes.tf"]
check('"demo.pdlab.dev" = {' in routes and "access        = true" in routes and ":9000" in routes, "route has Access and the port")
check(routes.count("{") == routes.count("}"), "route file keeps balanced braces")
for rel in ("pool.tf", "cloudflare-routes.tf"):
    o = before["environments/homelab/" + rel].splitlines()
    n = after["environments/homelab/" + rel].splitlines()
    check(all(line in n for line in o), "%s keeps every original line" % rel)
tasks = after["ansible/roles/demo-svc/tasks/main.yml"]
check("demo_svc_health_flags" in tasks and "flush_handlers" in tasks and tasks.rstrip().endswith("loop: \"{{ demo_svc_health_flags }}\""),
      "role ends on the health check that loops over every flag")
check('  - "db"\n  - "vault"' in after["ansible/roles/demo-svc/defaults/main.yml"], "defaults list both health flags")
check("@@" not in "".join(after[f] for f in added), "no placeholder is left in any new file")

print("case: refusals")
rc, _, err = run(root, "other-svc", "--vmid", str(vmid))
check(rc == 1 and "already named" in err, "a second service on the same VMID is refused")
rc, _, err = run(root, "demo-svc", "--vmid", str(free_vmid(root)))
check(rc == 1 and "already exists" in err, "an existing file is never overwritten")
rc, _, err = run(root, "Bad_Name", "--vmid", "200")
check(rc == 1 and "lowercase" in err, "a bad name is refused")
rc, _, err = run(root, "root", "--vmid", "200")
check(rc == 1 and "system account" in err, "a name that is a system account is refused")
for bad in ("all", "ungrouped", "on", "null", "no"):
    rc, _, err = run(root, bad, "--vmid", "200")
    check(rc == 1 and "implicit group" in err, "the name %s is refused" % bad)
rc, _, err = run(root, "ok-name", "--vmid", "300")
check(rc == 1 and "2 to 254" in err, "a VMID that is not an octet is refused")
rc, _, err = run(root, "ok-name", "--vmid", str(free_vmid(root)), "--description", "x ${evil}")
check(rc == 1 and "$" in err, "an interpolation in the description is refused")
rc, _, err = run(root, "ok-name", "--vmid", str(free_vmid(root)), "--health-path", "/a: b")
check(rc == 1 and "plain path" in err, "a health path that breaks YAML is refused")
rc, _, err = run(root, "ok-name", "--vmid", str(free_vmid(root)), "--port", "0")
check(rc == 1 and "--port" in err, "port 0 is refused")
rc, _, err = run(root, "ok-name", "--vmid", str(free_vmid(root)), "--route", "docs.pdlab.dev")
check(rc == 1 and "already names" in err, "a route another file names is refused")
rc, _, err = run(root, "ok-name", "--vmid", str(free_vmid(root)), "--route", "evil.example.com")
check(rc == 1 and "pdlab.dev" in err, "a route outside pdlab.dev is refused")
empty = tempfile.mkdtemp(prefix="new-service-empty-")
rc, _, err = run(empty, "ok-name", "--vmid", "200")
check(rc == 1 and "environments/homelab" in err, "an empty root is refused, not passed")
shutil.rmtree(empty)
shutil.rmtree(root)

print("case: teardown undoes the scaffold")
root = fresh()
base = snapshot(root)
v = free_vmid(root)
run(root, "gone-svc", "--vmid", str(v), "--route", "gone.pdlab.dev")
rc, out, err = run(root, "gone-svc", "--teardown", "--dry-run")
check(rc == 0 and "would remove" in out, "teardown dry run lists what it removes")
rc, out, err = run(root, "gone-svc", "--teardown")
check(rc == 0, "teardown exits 0 (%s)" % err.strip()[:100])
now = snapshot(root)
check(set(now) - set(base) == {"docs/runbooks/gone-svc.md"} and not set(base) - set(now), "teardown leaves only the runbook, kept as history")
changed = [f for f in base if now.get(f) != base[f]]
check(not changed, "teardown restores every edited file byte for byte (%s)" % ", ".join(changed))
rc, _, err = run(root, "sonarr-nothing", "--teardown")
check(rc == 1, "teardown of a name with no module is refused")
shutil.rmtree(root)

# Built at run time so the register check does not read a fake path as a real secret reference.
SECRET = "k" + "v/services/sec-svc"
print("case: YAML-reserved health flags are quoted, and teardown removes every route")
root = fresh()
base = snapshot(root)
v = free_vmid(root)
rc, _, err = run(root, "multi-svc", "--vmid", str(v), "--route", "one.pdlab.dev", "--health-flag", "on", "--health-flag", "null")
check(rc == 0, "scaffold with flags on and null exits 0 (%s)" % err.strip()[:80])
check('  - "on"\n  - "null"' in snapshot(root)["ansible/roles/multi-svc/defaults/main.yml"], "flags are written as quoted strings")
tfp = os.path.join(root, "environments/homelab/cloudflare-routes.tf")
with open(tfp, encoding="utf-8") as fh:
    txt = fh.read()
first = txt[txt.index('    "one.pdlab.dev" = {'):]
first = first[:first.index("\n    }\n") + 7]
with open(tfp, "w", encoding="utf-8") as fh:
    fh.write(txt.replace(first, first + "\n" + first.replace("one.pdlab.dev", "two.pdlab.dev")))
rc, out, err = run(root, "multi-svc", "--teardown")
final = snapshot(root)["environments/homelab/cloudflare-routes.tf"]
check(rc == 0 and "one.pdlab.dev" not in final and "two.pdlab.dev" not in final and "removed 2 route" in out, "teardown removes both routes that target the container (%s)" % err.strip()[:80])
shutil.rmtree(root)

print("case: secrets add a register entry and a deploy script, and teardown removes them")
root = fresh()
base = snapshot(root)
v = free_vmid(root)
rc, out, err = run(root, "sec-svc", "--vmid", str(v), "--secret", SECRET)
check(rc == 0, "scaffold with --secret exits 0 (%s)" % err.strip()[:100])
reg = snapshot(root).get("secrets/register.yml", "")
check("path: " + SECRET in reg and reg.startswith(base["secrets/register.yml"].rstrip("\n")), "register gains one entry and keeps the rest")
sh = os.path.join(root, "scripts", "deploy-sec-svc.sh")
check(os.path.isfile(sh) and os.access(sh, os.X_OK), "deploy script exists and is executable")
check(subprocess.run(["bash", "-n", sh]).returncode == 0, "deploy script parses under bash -n")
# A raw ESC byte makes `gh pr diff` refuse the PR, which failed the blast-radius check on #953.
check(b"\x1b" not in open(sh, "rb").read(), "deploy script holds no raw escape byte")
try:
    import yaml
    check(yaml.safe_load(reg)["secrets"][-1]["path"] == SECRET, "register still parses as YAML")
except ImportError:
    print("  skip register YAML parse: PyYAML not installed")
rc, _, err = run(root, "sec2", "--vmid", str(free_vmid(root)), "--secret", SECRET)
check(rc == 1 and "already lists" in err, "a secret path the register has is refused")
rc, _, err = run(root, "sec-svc", "--teardown")
now = snapshot(root)
check(rc == 0 and now.get("secrets/register.yml") == base["secrets/register.yml"], "teardown restores the register byte for byte (%s)" % err.strip()[:80])
check("scripts/deploy-sec-svc.sh" not in now, "teardown removes the deploy script")
shutil.rmtree(root)

print("case: --cd adds the deploy identity, the SSH CA play and its allowlist entry; teardown restores every file")
root = fresh()
base = snapshot(root)
v = free_vmid(root)
CDSECRET = "k" + "v/services/cd-svc"
rc, out, err = run(root, "cd-svc", "--vmid", str(v), "--cd", "--pet", "PET-9999", "--secret", CDSECRET)
check(rc == 0, "scaffold with --cd exits 0 (%s)" % err.strip()[:120])
after = snapshot(root)
added = sorted(set(after) - set(base))
for rel in ("ansible/playbooks/access/ssh-ca-cd-svc-%d.yml" % v, "environments/homelab/vault-config/deploy-cd-svc.tf",
            "ansible/inventory/host_vars/cd-svc-%d.yml" % v):
    check(rel in added, "adds " + rel)
check("@@" not in "".join(after[f] for f in added), "no placeholder is left in any new file")
play = after["ansible/playbooks/access/ssh-ca-cd-svc-%d.yml" % v]
check("guest_vmid: %d" % v in play and "[pedro, deploy-cd-svc]" in play and "hippocampus" not in play, "the SSH CA play names this service and no other")
check(max(len(w) for w in re.findall(r"[A-Za-z0-9_-]+", "ssh-ca-cd-svc-%d" % v)) < 32, "the play's name stays under the log masker's 32 characters")
vtf = after["environments/homelab/vault-config/deploy-cd-svc.tf"]
check('role_name         = "deploy-cd-svc"' in vtf and 'name     = "deploy-cd-svc"' in vtf and 'k' + 'v/data/services/cd-svc' in vtf, "the Vault identity is named deploy-<name> and reads the secret")
check('default     = "PeteDio-Labs/cd-svc"' in vtf and "workflow_ref = " in vtf, "the JWT role pins the app repo and deploy.yml")
check(after["scripts/lab-playbooks.txt"].rstrip().endswith("access/ssh-ca-cd-svc-%d.yml" % v), "the allowlist ends with the SSH CA play")
g = after["scripts/vault-config-guard.py"]
check('"deploy-cd-svc": {"services/cd-svc"},' in g and '"deploy-cd-svc": {"PeteDio-Labs/cd-svc"},' in g and '    "deploy-cd-svc",' in g, "the guard gains KV_READS, ROLE_PINS and SSH_SIGNERS_OWN rows")
check('"%d": { nesting: "0" }' % v in after["ansible/roles/lxc-features/defaults/main.yml"], "the VMID is declared with nesting 0, so the node-wide features run still passes and no restart is needed")
check("ProtectSystem" not in after["ansible/roles/cd-svc/templates/unit.service.j2"] and "cd_svc_binary_src" in after["ansible/roles/cd-svc/tasks/main.yml"], "the unit drops the nesting-only sandbox and the role places the binary")
import json
rb = after["docs/runbooks/cd-svc.md"]
blob = rb[rb.index("```json") + 7:rb.index("```", rb.index("```json") + 7)]
check(json.loads(blob)["service"] == "cd-svc" and json.loads(blob)["secrets"][0]["path"] == "services/cd-svc", "the runbook carries the deploy.json the app repo needs")
check("restart the container" not in after["docs/runbooks/cd-svc.md"].lower() and "lab-write" in after["docs/runbooks/cd-svc.md"], "the runbook has taps and a seed, no host step")
chk = subprocess.run([sys.executable, "-I", os.path.join(root, "scripts/vault-config-guard.py"), "--help"], capture_output=True, text=True)
check("SyntaxError" not in chk.stderr, "the edited guard still imports")
try:
    import yaml
    for rel in ("ansible/playbooks/access/ssh-ca-cd-svc-%d.yml" % v, "ansible/inventory/host_vars/cd-svc-%d.yml" % v):
        yaml.safe_load(after[rel])
    check(True, "the new YAML files parse")
except ImportError:
    print("  skip YAML parse: PyYAML not installed")
# The generated identity must match the one that passed the protected apply, field for field. The real file
# is the reference: a provider field it sets and the template omits is a plan the guard refuses.
ref = open(os.path.join(REPO, "environments/homelab/vault-config/hippocampus-cd.tf"), encoding="utf-8").read()
for field in ("allow_overwrite = false", 'algorithm_signer         = "default"', 'not_before_duration      = "30"',
              "allowed_domains_template = false", "port                     = 0"):
    check(field in ref and field in vtf, "the generated Vault identity sets `%s` as the reference does" % field)
rc, _, err = run(root, "long-service-name-here-x", "--vmid", str(free_vmid(root)), "--cd")
check(rc == 1 and "masks 32" in err, "a name whose SSH CA play reaches 32 characters is refused")
rc, _, err = run(root, "ok-svc", "--vmid", str(free_vmid(root)), "--cd", "--secret", "k" + "v/iac/minio")
check(rc == 1 and "KV_GRANT" in err, "a --cd secret outside kv/services and kv/db is refused")
rc, _, err = run(root, "terraform-plan", "--vmid", str(free_vmid(root)), "--cd")
check(rc == 1 and "collide" in err, "a --cd name whose deploy-<name> identity Terraform already declares is refused")
rc, _, err = run(root, "ok-svc", "--vmid", str(free_vmid(root)), "--cd-repo", "someone/else")
check(rc == 1 and "PeteDio-Labs" in err, "a --cd-repo outside the org is refused")
rc, out, err = run(root, "cd-svc", "--teardown")
now = snapshot(root)
check(rc == 0 and "REVOKE THE DEPLOY IDENTITY" in out and not [f for f in base if now.get(f) != base[f]] and set(now) - set(base) == {"docs/runbooks/cd-svc.md"}, "teardown restores every file byte for byte (%s)" % err.strip()[:100])
shutil.rmtree(root)

print("case: pve02 uses its own datastore and template")
root = fresh()
rc, _, _ = run(root, "second-svc", "--vmid", str(free_vmid(root)), "--node", "pve02")
tf = snapshot(root).get("environments/homelab/second_svc.tf", "")
check(rc == 0 and 'datastore_id     = "local-lvm"' in tf and "13.1-2" in tf, "pve02 gets local-lvm and 13.1-2")
shutil.rmtree(root)

print("examined: %d checks across 5 cases; %d failed" % (checks, len(fails)))
if checks == 0 or fails:
    sys.exit(1)
