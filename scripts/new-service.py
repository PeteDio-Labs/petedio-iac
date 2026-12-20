#!/usr/bin/env python3
"""Scaffold a new lab service: the LXC, its features, its pool entry, an optional Access route,
an Ansible inventory, role and playbook with a health check, and a runbook.

    scripts/new-service.py <name> --vmid <n> [--route host.pdlab.dev] [--port 8080]
                           [--health-flag db --health-flag vault] [--dry-run]

It writes what the `new-service` skill lists in sections 1, 2, 3 (route) and 4, and the runbook
from section 6. It does not seed a credential, write a deploy script or edit the vault. It
reserves nothing: until the PR merges, the VMID belongs to no one, so run it again from fresh
`main` and with `--check-prs` before you open the PR.

What it refuses, each with the reason printed:
  * a VMID that any tracked file already names (module, features map, inventory, host note);
  * with --check-prs, a VMID that an open petedio-iac PR adds;
  * a file it would overwrite, or an edit anchor it cannot find. It writes nothing then.

It prints what it examined, and exits non-zero when it examined nothing (PET-298).
Standard library only. Exit codes: 0 done, 1 refused, 2 usage.
"""
import argparse
import json
import os
import re
import subprocess
import sys

NAME_RE = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")
HOST_RE = re.compile(r"^([a-z0-9-]+\.)+pdlab\.dev$")
# Names that are, or could shadow, an account the container already has. The role runs
# ansible.builtin.user on the name with a nologin shell and a /opt home, so these would rewrite it.
RESERVED = {"root", "daemon", "bin", "sys", "sync", "games", "man", "lp", "mail", "news", "uucp", "proxy",
            "www-data", "backup", "list", "irc", "gnats", "nobody", "systemd", "sshd", "messagebus",
            "ubuntu", "debian", "admin", "ansible", "claude-ops", "postgres", "vault", "docker"}
# YAML 1.1 reads these as booleans or null, and Ansible's inventory group names include `all` and
# `ungrouped`. A service called `all` would run its play on every inventoried host.
YAML_OR_GROUP_WORDS = {"all", "ungrouped", "on", "off", "yes", "no", "y", "n", "true", "false", "null", "none", "nil"}
FLAG_RE = re.compile(r"^[a-z][a-z0-9_]*$")

# Per node: the datastore and template that each node carries (iac/.claude/rules/terraform.md).
# Changing either later REPLACES the container, so a wrong pair here costs a rebuild.
NODES = {
    "pve03": ("local", "debian-13-standard_13.6-1_amd64.tar.zst"),
    "pve02": ("local-lvm", "debian-13-standard_13.1-2_amd64.tar.zst"),
}

TF = '''# @@NAME@@ (LXC @@VMID@@): @@DESC@@@@PET_REF@@
#
# Scaffolded by scripts/new-service.py. Read before you merge:
#   * VMID = last IP octet, as everywhere here. @@VMID@@ was free in the repo and the host notes when
#     the script ran, and nothing reserves it. Check `pvesh` and the open PRs again before you merge.
#   * datastore_id and target_node force REPLACEMENT if changed later. @@NODE@@ uses `@@DATASTORE@@`.
#   * `features` is not set here. API tokens cannot set it: roles/lxc-features does, then the
#     operator restarts the container (docs/GOTCHAS.md).
#   * The plan for a new module says "1 to add". Read it, and stop on any destroy.

module "@@MOD@@" {
  source = "../../modules/proxmox-lxc"

  vm_id        = @@VMID@@
  hostname     = "@@NAME@@-@@VMID@@"
  ipv4_address = "192.168.50.@@VMID@@/24"

  cores            = @@CORES@@
  memory_dedicated = @@MEMORY@@
  disk_size        = @@DISK@@

  datastore_id     = "@@DATASTORE@@"
  target_node      = "@@NODE@@"
  template_file_id = "local:vztmpl/@@TEMPLATE@@"
  ssh_public_key   = var.ssh_public_key

  description = "@@DESC@@@@PET_REF@@. Managed by Terraform; app by services/configure-@@NAME@@.yml."
}

output "@@MOD@@_id" {
  description = "VMID of the @@NAME@@ container."
  value       = module.@@MOD@@.vm_id
}
'''

INVENTORY = '''# @@NAME@@: its own inventory source, so an edit to hosts.yml does not re-run playbooks that
# target it. LXC @@VMID@@ is created by Terraform (environments/homelab/@@MOD@@.tf) and configured by
# playbooks/services/configure-@@NAME@@.yml.
---
all:
  children:
    @@MOD@@:
      vars:
        ansible_user: root
        ansible_ssh_private_key_file: ~/.ssh/id_ed25519_ansible
      hosts:
        @@NAME@@-@@VMID@@:
          ansible_host: 192.168.50.@@VMID@@
'''

PLAYBOOK = '''---
# services/configure-@@NAME@@.yml: @@DESC@@ on LXC @@VMID@@@@PET_REF@@. Everything is in roles/@@NAME@@.
#
# ORDER, ONCE: terraform apply creates the container, playbooks/proxmox/configure-lxc-features.yml
# sets its features, the operator restarts it, then run this play. The health check at the end of
# the role fails until the service answers and every dependency flag is true.
#
#   ansible-playbook playbooks/services/configure-@@NAME@@.yml [--check --diff]

- name: Configure @@NAME@@ (LXC @@VMID@@)
  hosts: @@MOD@@
  become: true

  roles:
    - @@NAME@@
'''

DEFAULTS = '''---
# @@NAME@@ role defaults. Scaffolded by scripts/new-service.py.
@@PFX@@_user: @@NAME@@
@@PFX@@_group: @@NAME@@
@@PFX@@_home: /opt/@@NAME@@
@@PFX@@_port: @@PORT@@

# The unit starts this command. The scaffold names a binary that does not exist yet, so the
# service fails to start and the health check fails: a green run needs the real command.
@@PFX@@_exec_start: /opt/@@NAME@@/@@NAME@@

# The health route and every flag it must return true. A route that returns 200 with
# {"ok":true,"db":false} must fail the play, so list each dependency's flag (PET-590).
@@PFX@@_health_path: @@HEALTH_PATH@@
@@PFX@@_health_flags:
@@FLAGS_YAML@@
'''

TASKS = '''---
# @@NAME@@ role. Scaffolded by scripts/new-service.py. Replace the unit's ExecStart with the real
# command, add the tasks that place its files, and keep the health check as the last step.

- name: Create the @@NAME@@ group
  ansible.builtin.group:
    name: "{{ @@PFX@@_group }}"
    system: true

- name: Create the @@NAME@@ user
  ansible.builtin.user:
    name: "{{ @@PFX@@_user }}"
    group: "{{ @@PFX@@_group }}"
    system: true
    shell: /usr/sbin/nologin
    home: "{{ @@PFX@@_home }}"
    create_home: false

- name: Create the @@NAME@@ directory
  ansible.builtin.file:
    path: "{{ @@PFX@@_home }}"
    state: directory
    owner: "{{ @@PFX@@_user }}"
    group: "{{ @@PFX@@_group }}"
    mode: "0750"

# A unit with sandboxing (ProtectSystem, PrivateTmp, ProtectHome) needs nesting=1 on the
# container. roles/lxc-features declares it, and the container restarts before this play.
- name: Install the @@NAME@@ unit
  ansible.builtin.template:
    src: unit.service.j2
    dest: /etc/systemd/system/@@NAME@@.service
    owner: root
    group: root
    mode: "0644"
  notify: Restart @@NAME@@

# Handlers run only on a change. Start the unit here so a converged host with a stopped
# service does not pass the health check by luck.
- name: Enable and start @@NAME@@
  ansible.builtin.systemd:
    name: @@NAME@@
    enabled: true
    state: started
    daemon_reload: true

# Anything that handles a secret goes above this line with `no_log: true`, and never on argv.

- name: Run handlers before the health check
  ansible.builtin.meta: flush_handlers

# The health check is the last step, so it tests the files this play wrote.
- name: Read the @@NAME@@ health route
  ansible.builtin.uri:
    url: "http://127.0.0.1:{{ @@PFX@@_port }}{{ @@PFX@@_health_path }}"
    return_content: true
  register: @@PFX@@_health
  until: @@PFX@@_health.status == 200
  retries: 10
  delay: 3
  check_mode: false  # lab-action: read-only

- name: Require every dependency flag to be true
  ansible.builtin.assert:
    that:
      - @@PFX@@_health.json[item] is defined
      - @@PFX@@_health.json[item] | bool
    fail_msg: "Health route flag {{ item }} is not true: {{ @@PFX@@_health.json | to_json }}"
    quiet: true
  loop: "{{ @@PFX@@_health_flags }}"
'''

HANDLERS = '''---
- name: Restart @@NAME@@
  ansible.builtin.systemd:
    name: @@NAME@@
    state: restarted
    daemon_reload: true
'''

UNIT = '''# Managed by Ansible (roles/@@NAME@@).
[Unit]
Description=@@NAME@@
After=network-online.target
Wants=network-online.target

[Service]
User={{ @@PFX@@_user }}
Group={{ @@PFX@@_group }}
WorkingDirectory={{ @@PFX@@_home }}
ExecStart={{ @@PFX@@_exec_start }}
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths={{ @@PFX@@_home }}

[Install]
WantedBy=multi-user.target
'''

RUNBOOK = '''# @@NAME@@@@PET_TITLE@@

@@DESC@@, on `@@NAME@@-@@VMID@@` (LXC @@VMID@@, `192.168.50.@@VMID@@`, @@NODE@@).@@ROUTE_LINE@@

Scaffolded by `scripts/new-service.py`. Replace each `TODO` before you merge.

## How the pieces connect

| Piece | What it does | Where it is declared |
|---|---|---|
| LXC @@VMID@@ | Debian 13, @@CORES@@ cores, @@MEMORY@@ MiB, @@DISK@@ GiB, @@NODE@@ | `environments/homelab/@@MOD@@.tf`, `pool.tf`, `roles/lxc-features` |
| Service | TODO: what runs, and on which port (`@@PORT@@` by default) | `roles/@@NAME@@` |
@@ROUTE_ROW@@| Health check | Requires the health route to return `@@FLAGS_TEXT@@` as true | last tasks of `roles/@@NAME@@/tasks/main.yml` |

## First deploy: operator steps

1. Merge the PR. The apply on merge creates LXC @@VMID@@@@ROUTE_APPLY@@.
2. Converge the features: run `ansible-playbook playbooks/proxmox/configure-lxc-features.yml`
   from the Mac or 247. `lab-action` does not list this playbook.
3. Restart the container: `pct reboot @@VMID@@` on @@NODE@@. Check the running flag:
   `grep allow_nesting /var/lib/lxc/@@VMID@@/config`. The `features:` line of `pct config` is not proof.
4. TODO: any seed script runs here, after the Terraform that creates its policy and before the deploy
   that reads the value (`vault-seed` skill). Name who runs it.
5. Run `ansible-playbook playbooks/services/configure-@@NAME@@.yml`. Run it a second time and read
   `changed=0`.

## Prove it

- TODO: one check that only success leaves behind, such as a real request through the route.
- The play ends on the health check. A flag that is false or missing fails the play.

## Operate

- TODO: how to restart, upgrade, rotate and roll back.
- After the deploy, record the host in `vault/Hosts/hosts-inventory.md` and a host note.
'''

REGISTER = '''
  - path: @@SECRET@@
    owner: pedro
    rotation: "TODO: name the seed script (vault-seed skill), then the deploy script scripts/deploy-@@NAME@@.sh@@PET_REF@@."
    expiry: {rule: none}
    note: "Read by scripts/deploy-@@NAME@@.sh for @@NAME@@. Scaffolded: write the real note."
'''

DEPLOY = '''#!/usr/bin/env bash
# deploy-@@NAME@@.sh: read @@NAME@@'s secrets from Vault with YOUR Vault token and run
# services/configure-@@NAME@@.yml against @@NAME@@-@@VMID@@@@PET_REF@@.
#
@@SECRET_DOC@@#
# Each value reaches the play as an extra var in a 0700 temp directory that the script deletes on
# exit, and never on argv. A missing value is a hard stop, because a play that ran without it
# would report a green run over work that never happened.
#
#   ./scripts/deploy-@@NAME@@.sh [extra ansible-playbook args, such as --check --diff]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ANSIBLE_DIR="$REPO_ROOT/ansible"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

step() { printf '\\n\\033[1;36m== %s ==\\033[0m\\n' "$*"; }
die() { printf '\\033[1;31mABORT: %s\\033[0m\\n' "$*" >&2; exit 1; }

for t in vault jq ansible-playbook; do command -v "$t" >/dev/null || die "$t not in PATH"; done
vault token lookup >/dev/null 2>&1 || die "no usable Vault token. Log in with 'vault login' or set VAULT_TOKEN, then run again."

umask 077
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
printf '{}' > "$TMP/extra.json"

read_secret() { # <var name> <kv path> <field>
  local value
  value="$(vault kv get -field="$3" "$2" 2>/dev/null)" || die "$2 field $3 is unreadable. Is Vault sealed, or does your token lack read?"
  [ -n "$value" ] || die "$2 field $3 is empty."
  echo "  $1: present ($(printf '%s' "$value" | wc -c | tr -d ' ') characters)"
  VALUE="$value" jq --arg k "$1" '. + {($k): env.VALUE}' "$TMP/extra.json" > "$TMP/extra.next" && mv "$TMP/extra.next" "$TMP/extra.json"
}

step "Reading secrets from Vault"
@@SECRET_READS@@
step "Running services/configure-@@NAME@@.yml"
cd "$ANSIBLE_DIR"
ansible-playbook playbooks/services/configure-@@NAME@@.yml -e "@$TMP/extra.json" "$@"

step "Done"
echo "  Run it again: a converged host reports changed=0."
'''

ROUTE = '''
    # @@DESC@@@@PET_REF@@. A browser-gated route: Access shows the Authentik login.
    # access_emails is the whole boundary: keep it to Pedro alone. The origin must check the Access
    # audience itself (`bun-app` skill) or admit only LXC 112 in its firewall.
    "@@ROUTE@@" = {
      service       = "http://192.168.50.@@VMID@@:@@PORT@@"
      access        = true
      allowed_idps  = [cloudflare_zero_trust_access_identity_provider.authentik.id]
      access_emails = ["pedelgadillo@gmail.com"]
    }
'''


class Refusal(Exception):
    pass


def sub(text, mapping):
    for key, value in mapping.items():
        text = text.replace("@@" + key + "@@", value)
    left = re.findall(r"@@[A-Z_]+@@", text)
    if left:
        raise Refusal("internal error: unfilled placeholder " + left[0])
    return text


def read(root, rel):
    path = os.path.join(root, rel)
    if not os.path.isfile(path):
        raise Refusal("%s is missing. Run from a petedio-iac checkout, or pass --root." % rel)
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def vmid_users(root, vmid, examined):
    """Return where a tracked file already names this VMID, and count what was read."""
    hits = []
    tf_dir = os.path.join(root, "environments", "homelab")
    if not os.path.isdir(tf_dir):
        raise Refusal("environments/homelab is missing under %s. Run from a petedio-iac checkout, or pass --root." % root)
    for fn in sorted(os.listdir(tf_dir)):
        if fn.endswith(".tf"):
            examined["terraform files"] += 1
            with open(os.path.join(tf_dir, fn), encoding="utf-8") as fh:
                text = fh.read()
            if re.search(r"^\s*vm_id\s*=\s*%d\b" % vmid, text, re.M) or re.search(r"192\.168\.50\.%d\b(?!\d)" % vmid, text):
                hits.append("environments/homelab/" + fn)
    feat = read(root, "ansible/roles/lxc-features/defaults/main.yml")
    examined["features map"] += 1
    if re.search(r'^\s*"%d"\s*:' % vmid, feat, re.M):
        hits.append("ansible/roles/lxc-features/defaults/main.yml")
    inv_dir = os.path.join(root, "ansible", "inventory")
    for dirpath, _, files in os.walk(inv_dir):
        for fn in sorted(files):
            if fn.endswith((".yml", ".yaml")):
                examined["inventory files"] += 1
                with open(os.path.join(dirpath, fn), encoding="utf-8") as fh:
                    if re.search(r"192\.168\.50\.%d\b(?!\d)" % vmid, fh.read()):
                        hits.append(os.path.relpath(os.path.join(dirpath, fn), root))
    # The vault clone, when present beside the repo or named by $PETEDIO_VAULT.
    for cand in (os.environ.get("PETEDIO_VAULT"), os.path.join(root, "..", "vault"),
                 os.path.join(root, "..", "petedio-vault")):
        if cand and os.path.isdir(os.path.join(cand, "Hosts")):
            hosts = os.path.join(cand, "Hosts")
            examined["vault host notes"] += len([f for f in os.listdir(hosts) if f.endswith(".md")])
            for fn in sorted(os.listdir(hosts)):
                if fn.startswith("%d-" % vmid):
                    hits.append("vault Hosts/" + fn)
            inv = os.path.join(hosts, "hosts-inventory.md")
            if os.path.isfile(inv):
                examined["vault inventory"] += 1
                with open(inv, encoding="utf-8") as fh:
                    if re.search(r"(?<![\d.])%d(?!\d)\s*\|" % vmid, fh.read()):
                        hits.append("vault Hosts/hosts-inventory.md")
            break
    return hits


def open_pr_users(vmid, repo, examined):
    """Return open PRs whose added lines name this VMID. Raise when it cannot read the PRs."""
    def gh(args):
        proc = subprocess.run(["gh", "api"] + args, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise Refusal("--check-prs could not read GitHub (%s). Fix the access or leave the flag off, and say so in the PR." % proc.stderr.strip()[:200])
        return json.loads(proc.stdout)
    hits = []
    page = 1
    while True:
        prs = gh(["repos/%s/pulls?state=open&per_page=100&page=%d" % (repo, page)])
        for pr in prs:
            examined["open PRs"] += 1
            files = []
            fpage = 1
            while True:
                chunk = gh(["repos/%s/pulls/%d/files?per_page=100&page=%d" % (repo, pr["number"], fpage)])
                files += chunk
                if len(chunk) < 100:
                    break
                fpage += 1
            for f in files:
                if "patch" not in f and f.get("status") != "removed" and f.get("changes", 0) > 0:
                    raise Refusal("PR #%d file %s has no readable patch (too large or binary), so --check-prs cannot prove it leaves VMID %d alone. Read it by hand." % (pr["number"], f.get("filename"), vmid))
                patch = f.get("patch") or ""
                added = [ln[1:] for ln in patch.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
                for ln in added:
                    if (re.search(r"\bvm_id\s*=\s*%d\b" % vmid, ln) or re.search(r'^\s*"%d"\s*:' % vmid, ln)
                            or re.search(r"192\.168\.50\.%d\b(?!\d)" % vmid, ln)):
                        hits.append("PR #%d (%s)" % (pr["number"], pr["head"]["ref"]))
                        break
                else:
                    continue
                break
        if len(prs) < 100:
            break
        page += 1
    return hits


def insert_after_last(text, line_re, new_line, scope_start_re, label):
    """Insert new_line after the last line matching line_re, inside the block that starts at scope_start_re."""
    lines = text.split("\n")
    start = next((i for i, ln in enumerate(lines) if re.search(scope_start_re, ln)), None)
    if start is None:
        raise Refusal("anchor not found in %s: %s. The file changed shape; edit it by hand." % (label, scope_start_re))
    last = None
    for i in range(start + 1, len(lines)):
        if re.search(line_re, lines[i]):
            last = i
        elif last is not None and re.match(r"^\S", lines[i]) and not lines[i].startswith("#"):
            break  # next top-level key or block
        elif last is not None and re.match(r"^  \} : \{\}|^\s*\} : \{\}", lines[i]):
            break
    if last is None:
        raise Refusal("no entry to anchor on in %s. The file changed shape; edit it by hand." % label)
    lines.insert(last + 1, new_line)
    return "\n".join(lines)


def edit_pool(text, mod):
    if re.search(r"module\.%s\.vm_id" % re.escape(mod), text):
        raise Refusal("pool.tf already lists module.%s" % mod)
    new = "    %-12s = module.%s.vm_id" % (mod, mod)
    return insert_after_last(text, r"^\s+\w+\s*=\s*module\.\w+\.vm_id\s*$", new,
                             r"pool_lxc_members\s*=", "pool.tf")


def edit_features(text, vmid, name, desc):
    new = '  "%d": { nesting: "1" }                # %s-%d: %s; scaffolded, Debian 13' % (vmid, name, vmid, desc)
    return insert_after_last(text, r'^  "\d+":\s*\{', new, r"^lxc_features_declared:", "lxc-features")


def edit_routes(text, host, vmid, port, desc, pet_ref):
    if '"%s"' % host in text:
        raise Refusal("cloudflare-routes.tf already has %s" % host)
    lines = text.split("\n")
    start = next((i for i, ln in enumerate(lines) if re.match(r"^  routes = \{\s*$", ln)), None)
    if start is None:
        raise Refusal("anchor not found in cloudflare-routes.tf: `  routes = {`. Edit it by hand.")
    depth = 0
    end = None
    for i in range(start, len(lines)):
        code = re.sub(r'"[^"]*"', '""', lines[i].split("#")[0])
        depth += code.count("{") - code.count("}")
        if depth == 0:
            end = i
            break
    if end is None:
        raise Refusal("could not find the end of `routes = {` in cloudflare-routes.tf. Edit it by hand.")
    block = sub(ROUTE, {"DESC": desc, "PET_REF": pet_ref, "ROUTE": host, "VMID": str(vmid), "PORT": str(port)})
    lines[end:end] = block.rstrip("\n").split("\n")
    return "\n".join(lines)


def main(argv):
    ap = argparse.ArgumentParser(description="Scaffold a new lab service.")
    ap.add_argument("name", help="service name, lowercase with hyphens, such as code-ide")
    ap.add_argument("--vmid", type=int, default=None, help="VMID and last IP octet (2 to 254)")
    ap.add_argument("--description", default="TODO: one line on what this service does")
    ap.add_argument("--pet", help="the PET item, such as PET-1234")
    ap.add_argument("--node", choices=sorted(NODES), default="pve03")
    ap.add_argument("--cores", type=int, default=1)
    ap.add_argument("--memory", type=int, default=1024, help="MiB")
    ap.add_argument("--disk", type=int, default=8, help="GiB")
    ap.add_argument("--port", type=int, default=8080, help="the service port, used by the route and the health check")
    ap.add_argument("--health-path", default="/healthz")
    ap.add_argument("--health-flag", action="append", default=None,
                    help="a flag the health route must return true; repeat for each dependency (default: ok)")
    ap.add_argument("--secret", action="append", default=[], metavar="KV_PATH",
                    help="a Vault path the service reads, such as kv/services/<name>; repeat for each. Adds a secrets/register.yml entry and scripts/deploy-<name>.sh")
    ap.add_argument("--route", help="public host under pdlab.dev; adds an Access route behind Authentik")
    ap.add_argument("--root", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."),
                    help="the petedio-iac checkout (default: this script's repo)")
    ap.add_argument("--check-prs", action="store_true", help="also refuse a VMID that an open PR adds (needs gh)")
    ap.add_argument("--repo", default="PeteDio-Labs/petedio-iac")
    ap.add_argument("--no-vault", action="store_true", help="skip the vault host-note check (CI and tests only)")
    ap.add_argument("--teardown", action="store_true",
                    help="remove a scaffolded service: its files and its three edits. The merge then plans a destroy, which the destroy gate holds for a tap")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and write nothing")
    a = ap.parse_args(argv)

    try:
        return run(a)
    except Refusal as exc:
        print("REFUSED: %s" % exc, file=sys.stderr)
        return 1


def teardown(a):
    root = os.path.abspath(a.root)
    mod = a.name.replace("-", "_")
    tf_rel = "environments/homelab/%s.tf" % mod
    tf = read(root, tf_rel)
    m = re.search(r'^\s*vm_id\s*=\s*(\d+)\s*$', tf, re.M)
    if not m or 'module "%s"' % mod not in tf:
        raise Refusal("%s does not declare module %s with a vm_id. Tear down by hand." % (tf_rel, mod))
    vmid = int(m.group(1))
    if len(re.findall(r'^module "', tf, re.M)) != 1:
        raise Refusal("%s holds more than one module, so deleting it removes more than %s. Tear down by hand." % (tf_rel, a.name))
    edits = {}
    pool = read(root, "environments/homelab/pool.tf")
    pool_new, n = re.subn(r"^\s+%s\s*=\s*module\.%s\.vm_id\s*\n" % (re.escape(mod), re.escape(mod)), "", pool, flags=re.M)
    if n != 1:
        raise Refusal("pool.tf lists module.%s %d times, not once. Tear down by hand." % (mod, n))
    edits["environments/homelab/pool.tf"] = pool_new
    feat = read(root, "ansible/roles/lxc-features/defaults/main.yml")
    feat_new, n = re.subn(r'^  "%d":[^\n]*\n' % vmid, "", feat, flags=re.M)
    if n != 1:
        raise Refusal("the features map names %d %d times, not once. Tear down by hand." % (vmid, n))
    edits["ansible/roles/lxc-features/defaults/main.yml"] = feat_new
    routes = read(root, "environments/homelab/cloudflare-routes.tf")
    lines = routes.split("\n")
    removed_routes = 0
    while True:
        found = None
        for i, ln in enumerate(lines):
            if not re.match(r'^    "[a-z0-9.-]+pdlab\.dev" = \{\s*$', ln):
                continue
            depth, j = 0, i
            while j < len(lines):
                code = re.sub(r'"[^"]*"', '""', lines[j].split("#")[0])
                depth += code.count("{") - code.count("}")
                if depth == 0:
                    break
                j += 1
            if any("192.168.50.%d:" % vmid in x for x in lines[i:j + 1]):
                found = (i, j)
                break
        if not found:
            break
        i, j = found
        k = i
        while k > 0 and lines[k - 1].lstrip().startswith("#"):
            k -= 1
        if k > 0 and lines[k - 1].strip() == "":
            k -= 1
        del lines[k:j + 1]
        removed_routes += 1
    if removed_routes:
        edits["environments/homelab/cloudflare-routes.tf"] = "\n".join(lines)
    idx = range(removed_routes)
    reg_path = os.path.join(root, "secrets", "register.yml")
    if os.path.isfile(reg_path):
        reg = read(root, "secrets/register.yml")
        reg_new, n = re.subn(r"\n  - path: [^\n]+\n(?:    [^\n]*\n)*?    note: \"Read by scripts/deploy-%s\.sh for %s\.[^\n]*\n?" % (re.escape(a.name), re.escape(a.name)), "", reg)
        if n:
            edits["secrets/register.yml"] = reg_new
    removals = [tf_rel, "scripts/deploy-%s.sh" % a.name, "ansible/inventory/%s.yml" % a.name, "ansible/playbooks/services/configure-%s.yml" % a.name,
                "ansible/roles/%s" % a.name]
    verb = "would remove" if a.dry_run else "removed"
    if not a.dry_run:
        for rel, text in edits.items():
            with open(os.path.join(root, rel), "w", encoding="utf-8") as fh:
                fh.write(text)
        import shutil
        for rel in removals:
            path = os.path.join(root, rel)
            if os.path.isdir(path):
                shutil.rmtree(path)
            elif os.path.exists(path):
                os.remove(path)
    for rel in removals:
        print("  %s %s" % (verb, rel))
    for rel in edits:
        print("  %s edit %s" % ("would" if a.dry_run else "did", rel))
    print("examined: module %s (VMID %d), pool.tf, the features map; removed %d route block(s)" % (mod, vmid, removed_routes))
    print("Next: the merge plans a DESTROY of LXC %d. The destroy gate holds it for a tap, and a Proxmox backup is the only copy of the data." % vmid)
    print("      In the vault, mark Hosts/%d-*.md `status: destroyed` with a dated banner, and keep docs/runbooks/%s.md as history." % (vmid, a.name))
    return 0


def run(a):
    if a.teardown:
        if not NAME_RE.match(a.name):
            raise Refusal("name %r must be lowercase letters, digits and single hyphens" % a.name)
        return teardown(a)
    if a.name in YAML_OR_GROUP_WORDS or a.name.replace("-", "_") in YAML_OR_GROUP_WORDS:
        raise Refusal("name %r is a YAML boolean or null, or an Ansible implicit group (`all`, `ungrouped`). The play would target every host or read the name as a boolean. Pick another name." % a.name)
    if a.name in RESERVED or a.name.startswith(("systemd", "pve", "ssh")):
        raise Refusal("name %r is or resembles a system account, and the role would rewrite that account (shell, home, group). Pick another name." % a.name)
    if a.vmid is None:
        raise Refusal("--vmid is required")
    if not NAME_RE.match(a.name):
        raise Refusal("name %r must be lowercase letters, digits and single hyphens, starting with a letter" % a.name)
    if not 2 <= a.vmid <= 254:
        raise Refusal("VMID %d must be 2 to 254, because the VMID is the last octet of the IP" % a.vmid)
    if a.route and not HOST_RE.match(a.route):
        raise Refusal("route %r must be a host under pdlab.dev" % a.route)
    if a.route:
        tfd = os.path.join(os.path.abspath(a.root), "environments", "homelab")
        if os.path.isdir(tfd):
            for fn in sorted(os.listdir(tfd)):
                if fn.endswith(".tf"):
                    with open(os.path.join(tfd, fn), encoding="utf-8") as fh:
                        if '"%s"' % a.route in fh.read():
                            raise Refusal("%s already names %s" % (fn, a.route))
    if a.pet and not re.match(r"^(PET|MED)-\d+$", a.pet):
        raise Refusal("--pet %r must look like PET-1234" % a.pet)
    flags = a.health_flag or ["ok"]
    for f in flags:
        if not FLAG_RE.match(f):
            raise Refusal("health flag %r must be lowercase letters, digits and underscores" % f)
    if re.search(r'["\\\n$%#]', a.description):
        raise Refusal("--description may not contain a quote, backslash, newline, $, % or #: it lands in an HCL string and a YAML comment")
    if not re.match(r"^/[A-Za-z0-9._/-]*$", a.health_path):
        raise Refusal("--health-path %r must be a plain path such as /healthz" % a.health_path)
    for label, val, lo, hi in (("--port", a.port, 1, 65535), ("--cores", a.cores, 1, 64),
                               ("--memory", a.memory, 128, 262144), ("--disk", a.disk, 1, 4096)):
        if not lo <= val <= hi:
            raise Refusal("%s %d must be %d to %d" % (label, val, lo, hi))
    for sp in a.secret:
        if not re.match(r"^kv/[a-z0-9][a-z0-9/_-]*$", sp):
            raise Refusal("--secret %r must be a Vault KV path such as kv/services/%s" % (sp, a.name))
    root = os.path.abspath(a.root)
    mod = a.name.replace("-", "_")
    pfx = mod
    node_ds, node_tpl = NODES[a.node]
    pet_ref = " (%s)" % a.pet if a.pet else ""

    inv_root = os.path.join(root, "ansible", "inventory")
    for d, _, fs in os.walk(inv_root):
        for fn in sorted(fs):
            if fn.endswith((".yml", ".yaml")):
                with open(os.path.join(d, fn), encoding="utf-8") as fh:
                    if re.search(r"^\s+%s:\s*$" % re.escape(mod), fh.read(), re.M):
                        raise Refusal("inventory group %s already exists in %s" % (mod, os.path.relpath(os.path.join(d, fn), root)))
    examined = {k: 0 for k in ("terraform files", "features map", "inventory files", "vault host notes", "vault inventory", "open PRs")}
    hits = vmid_users(root, a.vmid, examined)
    if a.check_prs:
        hits += open_pr_users(a.vmid, a.repo, examined)
    if hits:
        raise Refusal("VMID %d is already named in: %s. Pick another from vault/Hosts/hosts-inventory.md." % (a.vmid, ", ".join(hits)))
    if examined["terraform files"] == 0:
        raise Refusal("examined 0 Terraform files. Is --root a petedio-iac checkout?")
    if not examined["vault host notes"]:
        if not a.no_vault:
            raise Refusal("no vault clone found, so burned and destroyed VMIDs cannot be checked. Clone petedio-vault beside the repo, set PETEDIO_VAULT, or pass --no-vault and say so in the PR.")
        print("WARNING: --no-vault. The VMID was not checked against vault/Hosts.", file=sys.stderr)
    if not a.check_prs:
        print("WARNING: --check-prs is off. An open PR may already take VMID %d." % a.vmid, file=sys.stderr)

    m = {
        "NAME": a.name, "MOD": mod, "PFX": pfx, "VMID": str(a.vmid), "DESC": a.description,
        "PET_REF": pet_ref, "PET_TITLE": " (%s)" % a.pet if a.pet else "",
        "NODE": a.node, "DATASTORE": node_ds, "TEMPLATE": node_tpl,
        "CORES": str(a.cores), "MEMORY": str(a.memory), "DISK": str(a.disk), "PORT": str(a.port),
        "HEALTH_PATH": a.health_path,
        "FLAGS_YAML": "\n".join('  - "%s"' % f for f in flags),
        "FLAGS_TEXT": ", ".join(flags),
        "ROUTE_LINE": (" Public at `https://%s` behind the Authentik login." % a.route) if a.route else "",
        "ROUTE_ROW": ("| Route | `%s` through the tunnel, Access with the Authentik login | `cloudflare-routes.tf` |\n" % a.route) if a.route else "",
        "ROUTE_APPLY": " and the route" if a.route else "",
        "ROUTE": a.route or "",
    }

    edits = {}
    new_files = {
        "environments/homelab/%s.tf" % mod: sub(TF, m),
        "ansible/inventory/%s.yml" % a.name: sub(INVENTORY, m),
        "ansible/playbooks/services/configure-%s.yml" % a.name: sub(PLAYBOOK, m),
        "ansible/roles/%s/defaults/main.yml" % a.name: sub(DEFAULTS, m),
        "ansible/roles/%s/tasks/main.yml" % a.name: sub(TASKS, m),
        "ansible/roles/%s/handlers/main.yml" % a.name: sub(HANDLERS, m),
        "ansible/roles/%s/templates/unit.service.j2" % a.name: sub(UNIT, m),
        "docs/runbooks/%s.md" % a.name: sub(RUNBOOK, m),
    }
    reg_text = None
    if a.secret:
        reg_text = read(root, "secrets/register.yml")
        for sp in a.secret:
            if re.search(r"^\s*-\s*path:\s*%s\s*$" % re.escape(sp), reg_text, re.M):
                raise Refusal("secrets/register.yml already lists %s" % sp)
        doc = "".join("#   %s -> field `value` (TODO: name the real fields and the extra vars)\n" % sp for sp in a.secret)
        reads = "".join('read_secret %s_secret "%s" value\n' % (mod, sp) if len(a.secret) == 1 else
                        'read_secret %s_secret_%d "%s" value\n' % (mod, i + 1, sp) for i, sp in enumerate(a.secret))
        new_files["scripts/deploy-%s.sh" % a.name] = sub(DEPLOY, dict(m, SECRET_DOC=doc, SECRET_READS=reads))
        add = "".join(sub(REGISTER, dict(m, SECRET=sp)) for sp in a.secret)
        edits["secrets/register.yml"] = reg_text.rstrip("\n") + "\n" + add
    for rel in new_files:
        if os.path.exists(os.path.join(root, rel)):
            raise Refusal("%s already exists. This script never overwrites." % rel)

    pool = read(root, "environments/homelab/pool.tf")
    edits["environments/homelab/pool.tf"] = edit_pool(pool, mod)
    feat = read(root, "ansible/roles/lxc-features/defaults/main.yml")
    edits["ansible/roles/lxc-features/defaults/main.yml"] = edit_features(feat, a.vmid, a.name, a.description)
    if a.route:
        routes = read(root, "environments/homelab/cloudflare-routes.tf")
        edits["environments/homelab/cloudflare-routes.tf"] = edit_routes(routes, a.route, a.vmid, a.port, a.description, pet_ref)

    verb = "would write" if a.dry_run else "wrote"
    if not a.dry_run:
        for rel, text in new_files.items():
            path = os.path.join(root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            if rel.endswith(".sh"):
                os.chmod(path, 0o755)
        for rel, text in edits.items():
            with open(os.path.join(root, rel), "w", encoding="utf-8") as fh:
                fh.write(text)
    for rel in new_files:
        print("  %s new   %s" % (verb, rel))
    for rel in edits:
        print("  %s edit  %s" % (verb, rel))
    print("examined: " + ", ".join("%d %s" % (v, k) for k, v in examined.items() if v) + "; VMID %d is unused there" % a.vmid)
    print("Next: replace each TODO, run `terraform fmt -recursive` and `terraform validate` in environments/homelab,")
    print("      `ansible-lint roles/ playbooks/` in ansible/, then follow docs/runbooks/%s.md." % a.name)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
