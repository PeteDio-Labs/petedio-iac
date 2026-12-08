#!/usr/bin/env python3
"""Tests for pr-touch.py. Run: python3 scripts/test-pr-touch.py"""
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
T = os.path.join(HERE, "pr-touch.py")


def run(*a):
    return subprocess.run(a, capture_output=True, text=True)


def case(change, body=""):
    """change: {path: content or None for delete}. Returns (rc, stdout)."""
    with tempfile.TemporaryDirectory() as d:
        git = lambda *a: run("git", "-C", d, "-c", "user.email=t@t", "-c", "user.name=t", *a)
        git("init", "-q", "-b", "main")
        for p, c in {"environments/homelab/a.tf": "a = 1\n", "ansible/playbooks/x.yml": "- hosts: media_dash\n  roles:\n    - role: demo\n",
                     "ansible/roles/demo/tasks/main.yml": "- debug: msg=hi\n",
                     "environments/homelab/b.tf": "resource \"proxmox_lxc\" \"a\" {}\nx = 1\n"}.items():
            os.makedirs(os.path.dirname(os.path.join(d, p)), exist_ok=True)
            open(os.path.join(d, p), "w").write(c)
        git("add", "-A"); git("commit", "-qm", "base"); git("checkout", "-qb", "pr")
        for p, c in change.items():
            f = os.path.join(d, p)
            if c is None:
                os.remove(f)
            elif isinstance(c, tuple):
                open(f, "w").write(c[1])
            else:
                os.makedirs(os.path.dirname(f), exist_ok=True)
                open(f, "a").write(c)
        git("add", "-A"); git("commit", "-qm", "pr")
        bf = os.path.join(d, "..", os.path.basename(d) + ".body")
        open(bf, "w").write(body)
        r = run(sys.executable, "-I", T, d, "--base", "main", "--head", "pr", "--body-file", bf)
        os.remove(bf)
        return r.returncode, r.stdout


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    return cond


ok = True
rc, out = case({"ansible/roles/demo/tasks/main.yml": "- debug: msg=two\n"})
ok &= check("role change maps to its playbook and host group", rc == 0 and "x.yml" in out and "media_dash" in out)
rc, out = case({"environments/homelab/a.tf": "region = \"us-east-1\"\n"})
ok &= check("wrong region fails without a reason", rc == 1 and "us-east-1" in out)
rc, out = case({"environments/homelab/a.tf": "region = \"us-east-1\"\n"}, "Touch-ok: CloudFront certificates live in us-east-1\n")
ok &= check("a Touch-ok line lets it pass and is echoed", rc == 0 and "CloudFront certificates" in out)
rc, out = case({"environments/homelab/a.tf": "region = \"us-east-2\"\n"})
ok &= check("home region passes", rc == 0 and "No flags" in out)
rc, out = case({"environments/homelab/a.tf": None})
ok &= check("deleted Terraform file is flagged", rc == 1 and "deleted Terraform file" in out)
rc, out = case({"environments/homelab/a.tf": "removed {\n  from = x.y\n}\n"})
ok &= check("removed block is flagged", rc == 1)
rc, out = case({"ansible/roles/demo/tasks/main.yml": "  state: stopped\n"})
ok &= check("stop is flagged", rc == 1 and "stops or disables" in out)
rc, out = case({"environments/homelab/a.tf": "resource \"x\" \"y\" {}\n"})
with_removed = None
ok &= check("an added declaration is not a removal", rc == 0)
rc, out = case({"environments/homelab/b.tf": ("replace", "x = 1\n")})
ok &= check("a declaration deleted from a kept file is flagged", rc == 1 and "proxmox_lxc.a" in out)
rc, out = case({"environments/homelab/a.tf": "++ x\nregion = \"eu-west-1\"\n"})
ok &= check("a content line starting with ++ does not hide later flags", rc == 1 and "eu-west-1" in out)
rc, out = case({}, "")
ok &= check("an empty diff passes", rc == 0)
rc, out = case({"README.md": "us-east-1 is denied\n"})
ok &= check("prose is not flagged", rc == 0)
r = run(sys.executable, "-I", T, "/nonexistent", "--base", "main", "--head", "pr")
ok &= check("unreadable diff exits 2", r.returncode == 2)
sys.exit(0 if ok else 1)
