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
        "ansible/roles/base/tasks/main.yml":
            "- name: Run as the IDE user\n  ansible.builtin.command:\n    expand_argument_vars: false\n    argv: [runuser, -u, coder, --, bash, -c, 'echo \"$HOME\"']\n",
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

def branch_case(label, files, token, code):
    """Commit `files` on a branch off a clean base, then run the changed-file rules over the branch."""
    g = tree()
    for c in (["init", "-q", "-b", "main"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"],
              ["switch", "-qc", "b"]):
        subprocess.run(["git", "-C", g, *c], check=True)
    for k, v in files.items():
        put(g, k, v)
    subprocess.run(["git", "-C", g, "add", "-A"], check=True)
    subprocess.run(["git", "-C", g, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"], check=True)
    rc, out = run(g, "--changed-from", "main")
    ok = rc == code and token in out
    print(("ok   " if ok else "FAIL ") + label)
    if not ok:
        fails.append(label)
        print(out)


H = "#!/usr/bin/env bash\nset -euo pipefail\n"
branch_case("argv: a token in curl -H is flagged (iac#925)",
            {"scripts/a1.sh": H + 'curl -sS -H "X-Vault-Token: $VAULT_TOKEN" "$url"\n'}, "scripts/a1.sh:3", 1)
branch_case("argv: a token after a line continuation is flagged",
            {"scripts/a2.sh": H + 'curl -sS \\\n  -H "Authorization: Bearer ${GH_TOKEN}" "$url"\n'}, "scripts/a2.sh:3", 1)
branch_case("argv: jq --arg of a secret is flagged",
            {"scripts/a3.sh": H + 'jq -n --arg t "$API_TOKEN" \'{t: $t}\'\n'}, "scripts/a3.sh:3", 1)
branch_case("argv: a header read from stdin with --config passes",
            {"scripts/a4.sh": H + 'printf \'header = "X-Vault-Token: %s"\\n\' "$VAULT_TOKEN" | curl -sS --config - "$url"\n'}, "argv: examined", 0)
branch_case("argv: a waiver with a reason passes",
            {"scripts/a5.sh": H + 'curl -H "X-Token: $VAULT_TOKEN" "$u"  # lint-ok: CI runner only\n'}, "argv: examined", 0)
branch_case("download: curl -o with no checksum is flagged (iac#926)",
            {"scripts/d1.sh": H + 'curl -fsSL -o /tmp/x.tgz https://example.com/x.tgz\ntar -xzf /tmp/x.tgz\n'}, "scripts/d1.sh:3", 1)
branch_case("download: the same fetch with sha256sum passes",
            {"scripts/d2.sh": H + 'curl -fsSL -o /tmp/x.tgz https://example.com/x.tgz\necho "$SUM  /tmp/x.tgz" | sha256sum -c -\n'}, "download: examined", 0)
branch_case("argv: a secret header beside --data-binary @file is still flagged",
            {"scripts/a6.sh": H + 'curl -sS -H "Authorization: Bearer $GH_TOKEN" --data-binary @/tmp/body "$url"\n'}, "scripts/a6.sh:3", 1)
branch_case("download: a release download with an Accept header and no checksum is flagged",
            {"scripts/d5.sh": H + 'curl -fsSL -H "Accept: application/octet-stream" -o /tmp/x.tgz https://example.com/x.tgz\n'}, "scripts/d5.sh:3", 1)
branch_case("download: an authenticated artifact download with no checksum is flagged",
            {"scripts/d6.sh": H + 'curl -sS -H "Authorization: Bearer $T" -o /tmp/tool https://api.example.com/x\n'}, "scripts/d6.sh:3", 1)
branch_case("download: an authenticated installer piped to bash is flagged",
            {"scripts/d7.sh": H + 'curl -sS -H "Authorization: Bearer $T" https://api.example.com/i.sh | bash\n'}, "scripts/d7.sh:3", 1)
branch_case("download: an authenticated API call that saves a response may carry a waiver",
            {"scripts/d8.sh": H + 'curl -sS -H "Authorization: Bearer $T" -o /tmp/r.json https://api.example.com/x  # lint-ok: JSON API response\n'}, "download: examined", 0)
branch_case("secretfile: an unrelated mktemp does not protect a key write",
            {"scripts/s3.sh": H + 'd=$(mktemp -d)\necho "$KEY" > /etc/app/private.key\n'}, "scripts/s3.sh:4", 1)
branch_case("secretfile: umask 007 leaves the file world-readable, so it is flagged",
            {"scripts/s4.sh": H + 'umask 007\necho "$KEY" > /etc/app/private.key\n'}, "scripts/s4.sh:4", 1)
branch_case("secretfile: a restrictive umask that is later relaxed no longer protects the write",
            {"scripts/s6.sh": H + 'umask 077\numask 022\necho "$KEY" > /etc/app/private.key\n'}, "scripts/s6.sh:5", 1)
branch_case("secretfile: a umask set after the write does not count",
            {"scripts/s5.sh": H + 'echo "$KEY" > /etc/app/private.key\numask 077\n'}, "scripts/s5.sh:3", 1)
branch_case("download: a variable URL with no checksum is flagged",
            {"scripts/d9.sh": H + 'URL=https://example.com/x.tgz\ncurl -fsSL -o /tmp/tool "$URL"\n'}, "scripts/d9.sh:4", 1)
branch_case("argv: a GitHub secrets expression in a header is flagged",
            {".github/workflows/w.yml": "on: push\njobs:\n  j:\n    runs-on: x\n    steps:\n      - run: |\n          curl -sSH \"Authorization: Bearer ${{ secrets.GH_TOKEN }}\" https://example.com\n"},
            ".github/workflows/w.yml:7", 1)
branch_case("argv: curl -u with a PASS variable is flagged",
            {"scripts/a7.sh": H + 'curl -u "$USER:$DB_PASS" "$u"\n'}, "scripts/a7.sh:3", 1)
branch_case("argv: a header read from a file named by a _FILE variable passes",
            {"scripts/a8.sh": H + 'curl -sS -H "@$TOKEN_FILE" "$u"\n'}, "argv: examined", 0)
branch_case("download: a checksum word in a comment does not count",
            {"scripts/d10.sh": H + '# TODO: add checksum\ncurl -fsSL -o /tmp/tool https://example.com/x\n'}, "scripts/d10.sh:4", 1)
branch_case("download: a redirect into a file is flagged",
            {"scripts/d11.sh": H + 'curl -fsSL https://example.com/x > /tmp/tool\n'}, "scripts/d11.sh:3", 1)
branch_case("secretfile: a later mode on a different task does not excuse a copy",
            {"ansible/roles/x/tasks/main.yml": "- name: Place\n  ansible.builtin.copy:\n    content: x\n    dest: /etc/app/api.token\n\n- name: Perms\n  ansible.builtin.file:\n    path: /x\n    mode: '0600'\n"},
            "copies `/etc/app/api.token` with no `mode:`", 1)
branch_case("download: curl piped to bash is flagged",
            {"scripts/d3.sh": H + 'curl -fsSL https://example.com/i.sh | bash\n'}, "scripts/d3.sh:3", 1)
branch_case("download: a status-code probe to /dev/null passes",
            {"scripts/d4.sh": H + 'curl -s -o /dev/null -w "%{http_code}" https://example.com/\n'}, "download: examined", 0)
branch_case("download: a get_url task with no checksum is flagged",
            {"ansible/roles/x/tasks/main.yml": "- name: Fetch\n  ansible.builtin.get_url:\n    url: https://example.com/x\n    dest: /opt/x\n    mode: \"0644\"\n"},
            "`get_url` has no `checksum:`", 1)
branch_case("download: a get_url task with checksum passes",
            {"ansible/roles/x/tasks/main.yml": "- name: Fetch\n  ansible.builtin.get_url:\n    url: https://example.com/x\n    dest: /opt/x\n    checksum: sha256:abc\n"},
            "download: examined", 0)
branch_case("secretfile: a key written by redirect with no umask is flagged (iac#705)",
            {"scripts/s1.sh": H + 'echo "$KEY" > /etc/app/private.key\nchmod 600 /etc/app/private.key\n'}, "scripts/s1.sh:3", 1)
branch_case("secretfile: the same write under umask 077 passes",
            {"scripts/s2.sh": H + 'umask 077\necho "$KEY" > /etc/app/private.key\n'}, "secretfile: examined", 0)
branch_case("secretfile: a copy of a secret dest with no mode is flagged",
            {"ansible/roles/x/tasks/main.yml": "- name: Place\n  ansible.builtin.copy:\n    content: x\n    dest: /etc/app/api.token\n"},
            "copies `/etc/app/api.token` with no `mode:`", 1)
branch_case("secretfile: a copy of a secret dest with mode passes",
            {"ansible/roles/x/tasks/main.yml": "- name: Place\n  ansible.builtin.copy:\n    content: x\n    dest: /etc/app/api.token\n    mode: \"0600\"\n"},
            "secretfile: examined", 0)

RU = "- name: Install as the IDE user\n  ansible.builtin.command:\n    argv:\n      - runuser\n      - -u\n      - coder\n      - --\n      - bash\n      - -c\n      - 'mkdir -p \"$HOME/x\"'\n"
expect("expandvars: a runuser command with $HOME and no expand_argument_vars is flagged (iac#931)",
       tree(**{"ansible/roles/x/tasks/main.yml": RU}), "runs runuser with an environment variable", 1)
expect("expandvars: expand_argument_vars false as a module option passes",
       tree(**{"ansible/roles/x/tasks/main.yml": RU.replace("    argv:\n", "    expand_argument_vars: false\n    argv:\n")}), "expandvars: examined 2, found 0", 0)
expect("expandvars: expand_argument_vars false under args passes",
       tree(**{"ansible/roles/x/tasks/main.yml": RU + "  args:\n    expand_argument_vars: false\n"}), "expandvars: examined 2, found 0", 0)
expect("expandvars: a jq variable in lower case passes",
       tree(**{"ansible/roles/x/tasks/main.yml": RU.replace('\\"$HOME/x\\"', "'.[$d]'").replace("'mkdir -p \"$HOME/x\"'", "'.[$d]'")}), "expandvars: examined 2, found 0", 0)

expect("expandvars: a shell task is not flagged, because shell has no such option",
       tree(**{"ansible/roles/x/tasks/main.yml": "- name: Shell as the IDE user\n  ansible.builtin.shell: runuser -u coder -- bash -c 'echo \"$HOME\"'\n"}),
       "expandvars: examined 1, found 0", 0)

TPL = "ExecStart=/usr/sbin/nft -f {{ my_ruleset | default('/etc/x.nft') }}\nA={{ reg.stdout | default('') }}\n"
REG = "- name: t\n  ansible.builtin.template: {src: a.j2, dest: /tmp/a}\n  register: %s\n"
expect("clobber: a register that replaces a template's input is flagged (iac#1125)",
       tree(**{"ansible/templates/a.j2": TPL, "ansible/roles/x/tasks/main.yml": REG % "my_ruleset"}), "`register: my_ruleset` replaces", 1)
expect("clobber: another name passes, and an attribute with a default is not an input",
       tree(**{"ansible/templates/a.j2": TPL, "ansible/roles/x/tasks/main.yml": REG % "my_ruleset_task" + REG % "stdout"}),
       "clobber: examined 1, found 0", 0)

# The real tree must pass, and must say what it read.
rc, out = run(ROOT)
print(("ok   " if rc == 0 else "FAIL ") + "the real tree passes")
if rc != 0:
    fails.append("real tree")
    print(out)
for rule in ("bool", "glob", "lambda", "alert", "clobber"):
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
