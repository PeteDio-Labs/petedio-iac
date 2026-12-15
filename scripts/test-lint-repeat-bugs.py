#!/usr/bin/env python3
"""Prove scripts/lint-repeat-bugs.py rejects each bug it names, and passes the real tree.

A rule that cannot fail is the bug this repo keeps shipping (PET-397), so every rule gets a
canary that must be flagged. Run:  python3 scripts/test-lint-repeat-bugs.py
"""
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "lint-repeat-bugs.py")
ROOT = os.path.join(HERE, "..")


def put(root, rel, text):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as fh:
        fh.write(text)


def run(root, *extra):
    r = subprocess.run([sys.executable, "-I", SCRIPT, "--root", root, *extra], capture_output=True, text=True)
    return r.returncode, r.stdout


def tree(**files):
    d = tempfile.mkdtemp()
    base = {
        "scripts/lint-allowed-runtimes.txt": "python3.13\n",
        "ansible/ok.yml": "- when: x_enabled | bool\n",
        ".github/workflows/callee.yml": "on: workflow_call\njobs:\n  j:\n    permissions:\n      contents: read\n    runs-on: x\n    steps: []\n",
        ".github/workflows/caller.yml": "on: push\njobs:\n  c:\n    permissions:\n      contents: read\n    uses: ./.github/workflows/callee.yml\n",
        "scripts/a.sh": "echo\n",
        "m.tf": 'runtime = "python3.13"\n',
        "ansible/roles/metric-alerts/defaults/main.yml":
            "alerts:\n  - name: ok\n    expr: 'node_filesystem_avail_bytes{a=\"b\"} / node_filesystem_size_bytes{a=\"b\"} < 0.1 and node_filesystem_avail_bytes{a=\"b\"} < 5 * 1024'\n",
    }
    base.update(files)
    for k, v in base.items():
        put(d, k, v)
    return d


fails = []


def expect(label, root, token, code):
    rc, out = run(root)
    ok = (rc == code) and (token in out)
    print(("ok   " if ok else "FAIL ") + label)
    if not ok:
        fails.append(label)
        print(out)


expect("bool: a flag without | bool is flagged",
       tree(**{"ansible/bad.yml": "- name: t\n  when: media_lifecycle_force\n"}), "media_lifecycle_force", 1)
expect("a clean tree passes", tree(), "bool: examined", 0)
expect("bool: PET-396's `_enable` read in a Jinja ternary is flagged",
       tree(**{"ansible/bad2.yml": "- ansible.builtin.service:\n    state: \"{{ 'started' if claude_remote_enable else 'stopped' }}\"\n"}),
       "claude_remote_enable", 1)
expect("bool: the same read with | bool passes",
       tree(**{"ansible/ok2.yml": "- ansible.builtin.service:\n    state: \"{{ 'started' if claude_remote_enable | bool else 'stopped' }}\"\n"}),
       "bool: examined", 0)
expect("bool: a flag in a list-form when is flagged",
       tree(**{"ansible/bad3.yml": "- name: t\n  when:\n    - other\n    - qbit_env_force\n"}), "qbit_env_force", 1)
expect("bool: a flag in a folded when is flagged",
       tree(**{"ansible/bad6.yml": "- name: t\n  when: >-\n    media_lifecycle_force\n    and other\n"}), "media_lifecycle_force", 1)
expect("bool: a folded when with | bool passes",
       tree(**{"ansible/ok6.yml": "- name: t\n  when: >-\n    media_lifecycle_force | bool\n    and other\n"}), "bool: examined", 0)
expect("perms: a callee asking for more than its caller grants is flagged",
       tree(**{".github/workflows/callee.yml": "on: workflow_call\njobs:\n  j:\n    permissions:\n      contents: read\n      issues: write\n    runs-on: x\n    steps: []\n"}),
       "grants `issues` below", 1)
expect("perms: a caller with no permissions at all is flagged",
       tree(**{".github/workflows/caller.yml": "on: push\njobs:\n  c:\n    uses: ./.github/workflows/callee.yml\n"}),
       "neither the job nor the workflow", 1)
expect("bool: a folded condition whose | bool wraps onto the next line passes",
       tree(**{"ansible/ok7.yml": "- name: t\n  when: >-\n    (media_lifecycle_force\n    | bool)\n"}), "bool: examined", 0)
expect("perms: an explicit empty job grant is not replaced by the workflow grant",
       tree(**{".github/workflows/caller.yml": "on: push\npermissions:\n  contents: read\njobs:\n  c:\n    permissions: {}\n    uses: ./.github/workflows/callee.yml\n"}),
       "grants `contents` below", 1)
expect("perms: a callee asking for write-all exceeds a scoped caller grant",
       tree(**{".github/workflows/callee.yml": "on: workflow_call\njobs:\n  j:\n    permissions: write-all\n    runs-on: x\n    steps: []\n"}),
       "grants `*` below", 1)
expect("glob: a disabled nullglob does not waive the loop",
       tree(**{"scripts/bad4.sh": "shopt -u nullglob\nfor f in /tmp/x/*.log; do\n  cat \"$f\"\ndone\n"}), "scripts/bad4.sh:2", 1)
expect("glob: a nullglob only named in a comment does not waive the loop",
       tree(**{"scripts/bad5.sh": "# shopt -s nullglob would fix this\nfor f in /tmp/x/*.log; do\n  cat \"$f\"\ndone\n"}), "scripts/bad5.sh:2", 1)
expect("glob: an enabled nullglob waives the loop",
       tree(**{"scripts/ok5.sh": "shopt -s nullglob\nfor f in /tmp/x/*.log; do\n  cat \"$f\"\ndone\n"}), "glob: examined", 0)
expect("glob: an unguarded glob loop is flagged",
       tree(**{"scripts/bad.sh": "for f in /tmp/x/*.log; do\n  cat \"$f\"\ndone\n"}), "scripts/bad.sh:1", 1)
expect("glob: a guarded loop passes",
       tree(**{"scripts/good.sh": "for f in /tmp/x/*.log; do\n  [ -e \"$f\" ] || continue\ndone\n"}), "glob: examined", 0)
expect("lambda: a runtime off the allowlist is flagged",
       tree(**{"old.tf": 'runtime = "python3.9"\n'}), "python3.9", 1)
expect("alert: a percent-only filesystem rule is flagged",
       tree(**{"ansible/roles/metric-alerts/defaults/main.yml":
               "alerts:\n  - name: disk-x\n    expr: '1 - node_filesystem_avail_bytes{a=\"b\"} / node_filesystem_size_bytes{a=\"b\"} > 0.85'\n"}),
       "disk-x", 1)
expect("alert: a rule with a bytes floor passes",
       tree(**{"ansible/roles/metric-alerts/defaults/main.yml":
               "alerts:\n  - name: disk-y\n    expr: '1 - node_filesystem_avail_bytes{a=\"b\"} / node_filesystem_size_bytes{a=\"b\"} > 0.85 and node_filesystem_avail_bytes{a=\"b\"} < 20 * 1024 * 1024'\n"}),
       "alert: examined 1, found 0", 0)

# pipefail needs git; a renamed and edited script counts too (diff-filter R).: a branch that adds a piping script with no pipefail must be flagged.
g = tree()
for c in (["init", "-q", "-b", "main"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"],
          ["switch", "-qc", "b"]):
    subprocess.run(["git", "-C", g, *c], check=True)
put(g, "scripts/new.sh", "#!/usr/bin/env bash\n# TODO: enable pipefail\nset -o pipefail\nset +o pipefail\nls | head -n 1\n")
subprocess.run(["git", "-C", g, "add", "-A"], check=True)
subprocess.run(["git", "-C", g, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"], check=True)
rc, out = run(g, "--changed-from", "main")
ok = rc == 1 and "scripts/new.sh: pipes while" in out  # a comment, and `pipefail` set then unset, must not count
print(("ok   " if ok else "FAIL ") + "pipefail: a changed piping script with no pipefail is flagged")
if not ok:
    fails.append("pipefail")
    print(out)

# The real tree must pass, and must say what it read.
rc, out = run(ROOT)
print(("ok   " if rc == 0 else "FAIL ") + "the real tree passes")
if rc != 0:
    fails.append("real tree")
    print(out)
for rule in ("bool", "glob", "lambda", "alert"):
    if f"{rule}: examined 0" in out:
        fails.append(f"{rule} read nothing")
        print(f"FAIL {rule} examined 0 on the real tree")

# A rename that also adds a pipe must be read (git reports it as R, not A).
g2 = tree(**{"scripts/old.sh": "#!/usr/bin/env bash\nset -o pipefail\necho one\necho two\necho three\n"})
for c in (["init", "-q", "-b", "main"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"],
          ["switch", "-qc", "b"], ["mv", "scripts/old.sh", "scripts/renamed.sh"]):
    subprocess.run(["git", "-C", g2, *c], check=True)
put(g2, "scripts/renamed.sh", "#!/usr/bin/env bash\necho one\necho two\necho three\nls | head -n 1\n")
subprocess.run(["git", "-C", g2, "add", "-A"], check=True)
subprocess.run(["git", "-C", g2, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"], check=True)
rc, out = run(g2, "--changed-from", "main")
ok = rc == 1 and "scripts/renamed.sh" in out
print(("ok   " if ok else "FAIL ") + "pipefail: a renamed and edited script is read")
if not ok:
    fails.append("rename")
    print(out)

print(f"{len(fails)} failed")
sys.exit(1 if fails else 0)
