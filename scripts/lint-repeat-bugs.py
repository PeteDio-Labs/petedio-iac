#!/usr/bin/env python3
"""Reject the code shapes that already shipped a bug here and that the stock linters accept.

Each rule names the bug it guards. Each rule prints what it examined, and a rule that examined
nothing exits non-zero, so a collapsed glob cannot pass (PET-397).

Rules:
  bool      An Ansible `when:` reads a flag variable with no `| bool`. `-e flag=false` arrives as
            the string "false", which is truthy (PET-396).
  glob      A shell `for x in <glob>` with no guard. `# lint-ok: <reason>` on the loop line waives it. An unmatched glob stays literal and the loop
            body runs once on a name that does not exist.
  lambda    A Lambda `runtime` outside scripts/lint-allowed-runtimes.txt. A runtime AWS retires
            fails at the next deploy, not at review.
  alert     A filesystem alert that judges by percent alone. A small disk fills while the percent
            stays low, and a large one pages too late. Known rules sit in scripts/lint-baseline.txt.
  pipefail  A shell script changed on this branch that pipes and sets no `pipefail`. A failed
            command at the head of a pipe reads as success (PET-19). Needs --changed-from.

Run:  python3 scripts/lint-repeat-bugs.py [--root DIR] [--changed-from REF]
"""
import argparse
import os
import re
import subprocess
import sys

FLAG = r"[a-z0-9_]*_(?:force|skip|enabled|confirm|dry_run|apply|override)"
SKIP_DIRS = {".git", "node_modules", ".terraform", "testdata"}


def walk(root, suffixes):
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in files:
            if f.endswith(suffixes):
                yield os.path.join(base, f)


def read(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def rule_bool(root):
    examined, found = 0, []
    pat = re.compile(r"^\s*-?\s*(?:when|failed_when|changed_when):\s*(.*)$")
    for path in walk(os.path.join(root, "ansible"), (".yml", ".yaml")):
        examined += 1
        for n, line in enumerate(read(path).splitlines(), 1):
            m = pat.match(line)
            if not m:
                continue
            expr = m.group(1)
            for v in re.finditer(r"(?<![\w.'\"])(" + FLAG + r")\b(?![\w.])(?!\s*\|\s*bool)", expr):
                tail = expr[v.end():]
                if re.match(r"\s*\|\s*bool", tail) or re.search(r"\|\s*bool\s*\)?\s*$", expr[: v.end() + 20]):
                    continue
                found.append(f"{path}:{n}: `{v.group(1)}` has no `| bool`")
    return examined, found


def rule_glob(root):
    examined, found = 0, []
    loop = re.compile(r"^\s*for\s+(\w+)\s+in\s+([^;]*[*?\[][^;]*);\s*do\b")
    guard = re.compile(r"\[\s+-[efdsL]\s+\"?\$\{?%s\b|nullglob|\|\|\s*continue")
    paths = list(walk(os.path.join(root, ".github"), (".yml",))) + \
        list(walk(os.path.join(root, "scripts"), (".sh",))) + \
        list(walk(os.path.join(root, "ansible"), (".sh", ".j2", ".yml")))
    for path in paths:
        text = read(path)
        lines = text.splitlines()
        examined += 1
        for n, line in enumerate(lines):
            m = loop.match(line)
            if not m or "$(" in m.group(2):
                continue
            if not re.search(r"[*?]", re.sub(r"\$\{[^}]*\}", "", m.group(2))):
                continue
            var = m.group(1)
            if "lint-ok:" in line:
                continue
            window = "\n".join(lines[max(0, n - 40): n + 4])
            if re.search(r"\[\s+-[efdsL]\s+\"?\$\{?" + var + r"\b", "\n".join(lines[n: n + 4])) or \
                    "nullglob" in window or re.search(r"\|\|\s*continue", "\n".join(lines[n: n + 4])):
                continue
            found.append(f"{path}:{n + 1}: `for {var} in {m.group(2).strip()}` has no `[ -e \"${var}\" ]` guard")
    return examined, found


def rule_lambda(root):
    allowed = {l.strip() for l in read(os.path.join(root, "scripts", "lint-allowed-runtimes.txt")).splitlines()
               if l.strip() and not l.lstrip().startswith("#")}
    examined, found = 0, []
    pat = re.compile(r'^\s*runtime\s*=\s*"((?:python|nodejs|java|dotnet|ruby|go|provided)[^"]*)"')
    for path in walk(root, (".tf",)):
        for n, line in enumerate(read(path).splitlines(), 1):
            m = pat.match(line)
            if not m:
                continue
            examined += 1
            if m.group(1) not in allowed:
                found.append(f"{path}:{n}: runtime `{m.group(1)}` is not in scripts/lint-allowed-runtimes.txt")
    return examined, found


def rule_alert(root):
    base = os.path.join(root, "scripts", "lint-baseline.txt")
    known = {l.split("#")[0].strip() for l in read(base).splitlines()} if os.path.exists(base) else set()
    examined, found = 0, []
    for path in walk(os.path.join(root, "ansible"), ("main.yml",)):
        if "metric-alerts" not in path or not path.endswith("defaults/main.yml"):
            continue
        text = read(path)
        blocks = re.split(r"(?m)^\s*-\s+name:\s*", text)[1:]
        for b in blocks:
            name = b.split("\n", 1)[0].strip()
            if "node_filesystem" not in b or "predict_linear" in b.split("expr:", 1)[-1][:40]:
                continue
            examined += 1
            ratio = re.search(r"node_filesystem_size_bytes", b) and re.search(r"[<>]\s*0?\.\d+", b)
            absolute = re.search(r"node_filesystem_avail_bytes\{[^}]*\}\s*[<>]\s*[\d* ]*1024", b)
            if ratio and not absolute and name not in known:
                found.append(f"{path}: alert `{name}` judges a filesystem by percent alone; add a bytes floor or list it in scripts/lint-baseline.txt")
    return examined, found


def rule_pipefail(root, ref):
    if not ref:
        return None
    out = subprocess.run(["git", "-C", root, "diff", "--name-only", "--diff-filter=AM", f"{ref}...HEAD"],
                         capture_output=True, text=True, check=True).stdout.split()
    examined, found = 0, []
    for rel in out:
        p = os.path.join(root, rel)
        if rel.endswith(".j2") or not os.path.isfile(p):
            continue
        text = read(p)
        first = text.splitlines()[0] if text else ""
        if not (rel.endswith(".sh") or re.match(r"#!.*\b(ba)?sh\b", first)):
            continue
        examined += 1
        code = [l for l in text.splitlines() if not l.lstrip().startswith("#")]
        pipes = any(re.search(r"[^|]\|[^|]", l) for l in code)
        if pipes and "pipefail" not in text:
            found.append(f"{rel}: pipes without `set -o pipefail`")
    return examined, found


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    ap.add_argument("--changed-from", default="")
    a = ap.parse_args()
    root = os.path.abspath(a.root)
    rules = [("bool", rule_bool(root)), ("glob", rule_glob(root)), ("lambda", rule_lambda(root)),
             ("alert", rule_alert(root)), ("pipefail", rule_pipefail(root, a.changed_from))]
    bad = False
    for name, res in rules:
        if res is None:
            print(f"{name}: skipped (no --changed-from)")
            continue
        examined, found = res
        print(f"{name}: examined {examined}, found {len(found)}")
        for f in found:
            print(f"::error::{f}")
        if found or (examined == 0 and name != "pipefail"):
            bad = True
            if examined == 0:
                print(f"::error::{name} examined nothing, so its pass would mean nothing")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
