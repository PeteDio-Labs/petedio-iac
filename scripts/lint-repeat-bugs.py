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
  perms     A workflow calls a reusable workflow that asks for more `permissions` than the caller
            grants. GitHub never starts the run and leaves no log (PET-430).
  pipefail  A shell script changed on this branch that pipes and sets no `pipefail`. A failed
            command at the head of a pipe reads as success (PET-19). Needs --changed-from.
  argv      A changed script or workflow puts a secret in a command's arguments: `curl -H "...$TOKEN"`,
            `jq --arg x "$SECRET"`. Any user can read arguments in `ps` (iac#925, iac#705).
            Needs --changed-from. `# lint-ok: <reason>` on the line waives it.
  download  A changed script fetches a file with `curl -o` or `wget`, or a `get_url` task, and nothing in
            the file checks a checksum or signature (iac#926). Needs --changed-from.
  secretfile  A changed script writes a secret-named file by redirect with no earlier `umask 077`, or an Ansible
            copy or template of a secret-named dest with no `mode:`. The file
            exists readable until a later `chmod` (iac#705). Needs --changed-from.
  expandvars  An Ansible `command` task (not `shell`) that runs `runuser` and puts an environment variable such as `$HOME` in its
            arguments, with no `expand_argument_vars: false`. Ansible expands the variable with root's
            environment before runuser starts, so `$HOME` became `/root` (iac#931). `# lint-ok: <reason>`
            on the task's first line waives it.

  clobber   A task registers a result under a name that a template reads as an optional input
            (`{{ name | default(...) }}`). The result replaces the input, so the template renders the
            whole result dictionary (iac#1125). `# lint-ok: <reason>` on the register line waives it.

Every rule above that reads changed files covers the Codex findings tallied in docs/codex-findings.md.

Run:  python3 scripts/lint-repeat-bugs.py [--root DIR] [--changed-from REF]
"""
import argparse
import json
import os
import re
import subprocess
import sys

FLAG = r"[a-z0-9_]*_(?:force|skip|enable|enabled|confirm|dry_run|apply|override)"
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


def _unbooled(expr):
    """Yield each flag in `expr` that no `| bool` follows before the next boolean connector."""
    for v in re.finditer(r"(?<![\w.'\"-])(" + FLAG + r")\b(?![\w.:])", expr):
        tail = re.split(r"\s(?:and|or|else)\s|}}|%}", expr[v.end():], maxsplit=1)[0]
        if re.search(r"\|\s*bool\b", tail) or re.match(r"\s+is\s+", tail):
            continue
        yield v.group(1)


def rule_bool(root):
    examined, found = 0, []
    key = re.compile(r"^(\s*)-?\s*(?:when|failed_when|changed_when|that):\s*(.*)$")
    jinja = re.compile(r"{{.*?}}|{%.*?%}")
    for path in walk(os.path.join(root, "ansible"), (".yml", ".yaml")):
        examined += 1
        block = None  # (indent, "list" | "body") of a `when:` whose condition sits on the lines below
        body = []  # (line number, text) of a folded or literal body, checked as one expression

        def flush():
            if body:
                for flag in _unbooled(" ".join(t for _, t in body)):
                    found.append(f"{path}:{body[0][0]}: `{flag}` is read with no `| bool`")
                body.clear()

        for n, raw in enumerate(read(path).splitlines(), 1):
            line = re.sub(r"(?<!\S)#.*$", "", raw)
            if not line.strip():
                continue
            indent = len(line) - len(line.lstrip())
            exprs = [m.group(0) for m in jinja.finditer(line)]
            m = key.match(line)
            if m:
                flush()
                value = m.group(2).strip()
                if re.fullmatch(r"[>|][+-]?", value):
                    block = (len(m.group(1)), "body")
                elif not value:
                    block = (len(m.group(1)), "list")
                else:
                    block = None
                    exprs.append(value)
            elif block is not None:
                if indent > block[0] and (block[1] == "body" or line.lstrip().startswith("-")):
                    if block[1] == "list":
                        exprs.append(line.lstrip().lstrip("-"))
                    else:
                        body.append((n, line.strip()))
                else:
                    flush()
                    block = None
            for e in exprs:
                for flag in _unbooled(e):
                    found.append(f"{path}:{n}: `{flag}` is read with no `| bool`")
        flush()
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
            window = "\n".join(l for l in lines[max(0, n - 40): n] if not l.lstrip().startswith("#"))
            if re.search(r"\[\s+-[efdsL]\s+\"?\$\{?" + var + r"\b", "\n".join(lines[n: n + 4])) or \
                    re.search(r"shopt\s+-s\s+nullglob", window) and not re.search(r"shopt\s+-u\s+nullglob", window.split("shopt -s nullglob")[-1]) or re.search(r"\|\|\s*continue", "\n".join(lines[n: n + 4])):
                continue
            found.append(f"{path}:{n + 1}: `for {var} in {m.group(2).strip()}` has no `[ -e \"${var}\" ]` guard")
    return examined, found


LEVEL = {"none": 0, "read": 1, "write": 2}


def _perms(node):
    """Normalise a `permissions:` value to {scope: level}. A string such as read-all covers every scope."""
    if node is None:
        return None
    if isinstance(node, str):
        return {"*": LEVEL.get(node.split("-")[0], 0)}
    return {k: LEVEL.get(str(v), 0) for k, v in node.items()}


def _granted(perms, scope):
    return perms.get(scope, perms.get("*", 0))


def rule_perms(root):
    """A reusable workflow that asks for more than its caller grants never starts, and leaves no log (PET-430)."""
    import yaml  # PyYAML ships on GitHub-hosted runners; the workflow installs it by version anyway
    wf_dir = os.path.join(root, ".github", "workflows")
    docs = {}
    for path in walk(wf_dir, (".yml", ".yaml")):
        docs[os.path.basename(path)] = yaml.safe_load(read(path)) or {}
    examined, found = 0, []
    for name, doc in sorted(docs.items()):
        top = _perms(doc.get("permissions"))
        for job_id, job in (doc.get("jobs") or {}).items():
            uses = str(job.get("uses", ""))
            m = re.match(r"(?:\./|[\w.-]+/[\w.-]+/)\.github/workflows/([\w.-]+\.ya?ml)", uses)
            if not m or m.group(1) not in docs:
                continue
            examined += 1
            callee = docs[m.group(1)]
            jp = _perms(job.get("permissions"))
            grant = jp if jp is not None else top
            if grant is None:
                found.append(f"{name}: job `{job_id}` calls {m.group(1)} and neither the job nor the workflow sets `permissions`")
                continue
            ctop = _perms(callee.get("permissions")) or {}  # no workflow-level block asks for nothing
            asked = {}
            for cj in (callee.get("jobs") or {}).values():
                cp = _perms(cj.get("permissions"))
                for scope, level in (cp if cp is not None else ctop).items():
                    asked[scope] = max(asked.get(scope, 0), level)
            for scope, level in asked.items():
                # `*` is read-all or write-all: only a caller grant of the same form covers it.
                if level > _granted(grant, scope):
                    found.append(f"{name}: job `{job_id}` grants `{scope}` below what {m.group(1)} asks for")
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


def rule_pipefail(root, ref, head="HEAD"):
    if not ref:
        return None
    out = subprocess.run(["git", "-C", root, "diff", "--name-only", "--diff-filter=AMR", f"{ref}...{head}"],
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
        on, bad = False, False
        for l in code:
            m = re.match(r"\s*set\s+([-+])[a-zA-Z]*o\s+pipefail\b|\s*set\s+[-+][a-zA-Z]*\s+([-+])o\s+pipefail\b", l)
            if m:
                on = (m.group(1) or m.group(2)) == "-"
            elif re.search(r"[^|]\|[^|]", l) and not on:
                bad = True
        if bad:
            found.append(f"{rel}: pipes while `pipefail` is off; put `set -o pipefail` before the first pipe")
    return examined, found


def _changed(root, ref, head):
    out = subprocess.run(["git", "-C", root, "-c", "core.quotepath=off", "diff", "-z", "--name-only", "--diff-filter=AMR", f"{ref}...{head}"],
                         capture_output=True, text=True, check=True).stdout.split("\0")
    return [r for r in out if r and os.path.isfile(os.path.join(root, r))]


def _logical_lines(text):
    """Yield (line number, text) with backslash continuations joined and comment lines dropped."""
    buf, start = "", 0
    for n, raw in enumerate(text.splitlines(), 1):
        if raw.lstrip().startswith("#"):
            continue
        if not buf:
            start = n
        if raw.rstrip().endswith("\\"):
            buf += raw.rstrip()[:-1] + " "
            continue
        yield start, buf + raw
        buf = ""
    if buf:
        yield start, buf


SECRET = r"[A-Za-z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|PASS|AUTH|API_?KEY|PRIVATE_?KEY|JWT)[A-Za-z0-9_]*"
# A variable that names a file or directory holds a path, not the secret.
VAR = r"(?:\$\{?(?![A-Za-z0-9_]*_(?:FILE|PATH|DIR)\b)" + SECRET + r"|\$\{\{\s*(?:secrets|env)\.[A-Za-z0-9_]+\s*\}\})"
FLAG_H = r"(?:-[A-Za-z]*[HudF]|--header|--user|--data[\w-]*|--form-string|--oauth2-bearer)"
ARGV_CURL = re.compile(r"\bcurl\b[^|\n]*?\s" + FLAG_H + r"\s+[\"']?(?!@)[^\n]*?" + VAR)
ARGV_JQ = re.compile(r"\bjq\b[^|\n]*?--arg(?:json)?\s+\w+\s+[\"']?" + VAR)
SHELLISH = re.compile(r"#!.*\b(ba)?sh\b")


def _shell_texts(root, ref, head):
    """Yield (relative path, text) for each changed shell script, workflow or Ansible file."""
    for rel in _changed(root, ref, head):
        if rel.endswith((".tftpl",)):
            continue
        text = read(os.path.join(root, rel))
        first = text.splitlines()[0] if text else ""
        if rel.endswith((".sh", ".yml", ".yaml", ".j2")) or SHELLISH.match(first):
            yield rel, text


def rule_argv(root, ref, head="HEAD"):
    if not ref:
        return None
    examined, found = 0, []
    for rel, text in _shell_texts(root, ref, head):
        examined += 1
        for n, line in _logical_lines(text):
            if "lint-ok:" in line:
                continue
            # Reading one argument from a file protects only that argument, so nothing else exempts the line.
            if ARGV_CURL.search(line) or ARGV_JQ.search(line):
                found.append(f"{rel}:{n}: a secret is in a command's arguments; read it from a file or stdin (`-H @file`, `--config -`, `jq --rawfile`)")
    return examined, found


CHECKS = re.compile(r"sha(256|512)sum|\bshasum\b|\bchecksum:|gpg\s+--verify|cosign\s+verify|minisign\s+-V", re.I)
LOCAL = re.compile(r"https?://(localhost|127\.|192\.168\.|10\.|\$\{?[A-Z_]*(LOCAL|LAN|VAULT|MINIO)[A-Z_]*)", re.I)


def rule_download(root, ref, head="HEAD"):
    if not ref:
        return None
    examined, found = 0, []
    fetch = re.compile(r"\b(?:curl\b[^|\n]*\s(?:-[a-zA-Z]*[oO]\b|--output\b|--remote-name\b)|wget\b(?![^|\n]*\s-O\s*-\s)|curl\b[^\n]*\|\s*(?:sudo\s+)?(?:(?:ba)?sh|tar)\b|curl\b[^|\n]*\s>\s*\S)")
    for rel, text in _shell_texts(root, ref, head):
        examined += 1
        has_check = any(CHECKS.search(l) for _, l in _logical_lines(text))
        for n, line in _logical_lines(text):
            if "lint-ok:" in line or LOCAL.search(line):
                continue
            # Only a probe that discards its output is not a download. A credential header does not make a
            # response any safer to run, so an authenticated artifact fetch needs a checksum too.
            if re.search(r"-o\s*/dev/null", line):
                continue
            if not has_check and fetch.search(line):
                found.append(f"{rel}:{n}: downloads a file and the file checks no checksum or signature")
        if rel.endswith((".yml", ".yaml")):
            for m in re.finditer(r"(?m)^(\s*)(?:- )?(?:ansible\.builtin\.)?get_url:\s*\n((?:\1\s+.*\n?)+)", text):
                body = m.group(2)
                if "checksum" not in body and "lint-ok:" not in body and not LOCAL.search(body):
                    found.append(f"{rel}:{text[:m.start()].count(chr(10)) + 1}: `get_url` has no `checksum:`")
    return examined, found


SECRET_PATH = re.compile(r"(?:key|token|secret|\.pem|passw|cred|\.env|jwt)", re.I)


def _tasks(node):
    """Yield every mapping inside a parsed playbook or task file that looks like a task."""
    if isinstance(node, list):
        for item in node:
            yield from _tasks(item)
    elif isinstance(node, dict):
        yield node
        for key in ("tasks", "block", "rescue", "always", "handlers", "pre_tasks", "post_tasks"):
            yield from _tasks(node.get(key))


def rule_secretfile(root, ref, head="HEAD"):
    if not ref:
        return None
    examined, found = 0, []
    write = re.compile(r"(?:>>?|\btee\s+(?:-a\s+)?)\s*[\"']?([^\s\"'|;&)]+)")
    for rel, text in _shell_texts(root, ref, head):
        examined += 1
        if rel.endswith((".yml", ".yaml")):
            import yaml  # PyYAML is installed by the workflow, as for the perms rule
            try:
                doc = yaml.safe_load(text)
            except yaml.YAMLError:
                continue
            for task in _tasks(doc):
                for mod in ("copy", "template", "ansible.builtin.copy", "ansible.builtin.template"):
                    args = task.get(mod)
                    if not (isinstance(args, dict) and SECRET_PATH.search(str(args.get("dest", ""))) and "mode" not in args):
                        continue
                    rows = text.splitlines()
                    at = next((i for i, r in enumerate(rows) if str(args["dest"]) in r), 0)
                    if not re.search(r"lint-ok:", "\n".join(rows[max(0, at - 4): at + 1])):
                        found.append(f"{rel}: task `{task.get('name', '?')}` copies `{args['dest']}` with no `mode:`")
            continue
        if rel.endswith((".yml", ".yaml", ".j2")):
            continue
        safe = False  # a `umask` that removes group and other bits, set on an earlier line than the write
        for n, line in _logical_lines(text):
            um = re.search(r"\bumask\s+(\d+)\b", line)
            if um:  # the latest mask decides: group and other bits must both be removed
                digits = um.group(1)[-2:].rjust(2, "0")
                safe = digits == "77"
            if "lint-ok:" in line:
                continue
            for m in write.finditer(line):
                target = m.group(1)
                if target.startswith(("/dev/", "&")) or "$((" in target:
                    continue
                if SECRET_PATH.search(target) and not safe:
                    found.append(f"{rel}:{n}: writes `{target}` with no earlier `umask 077`; it stays readable until a later `chmod`. Write it under `umask 077`")
    return examined, found


def rule_expandvars(root):
    """Flag a `runuser` command task that leaves Ansible to expand `$VAR` in its arguments."""
    import yaml  # PyYAML is installed by the workflow, as for the perms rule
    examined, found = 0, []
    # Upper-case names and `${...}` are environment variables. A lower-case `$d` is a jq or awk variable, which Ansible leaves alone.
    var = re.compile(r"\$(?:\{[A-Za-z_]\w*\}|[A-Z_][A-Z0-9_]*)")
    for path in walk(os.path.join(root, "ansible"), (".yml", ".yaml")):
        text = read(path)
        if "runuser" not in text:
            continue
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError:
            continue
        rows = text.splitlines()
        for task in _tasks(doc):
            # Only the command module expands argument variables and has the option; shell passes its text to a shell.
            for mod in ("command", "ansible.builtin.command"):
                args = task.get(mod)
                if args is None:
                    continue
                merged = dict(args) if isinstance(args, dict) else {"cmd": args}
                merged.update(task.get("args") or {})
                body = json.dumps(merged.get("argv", merged.get("cmd", "")))
                if "runuser" not in body:
                    continue
                examined += 1
                if not var.search(body) or merged.get("expand_argument_vars") is False:
                    continue
                name = str(task.get("name", "?"))
                at = next((i for i, r in enumerate(rows) if name in r), 0)
                if "lint-ok:" in "\n".join(rows[at: at + 2]):
                    continue
                found.append(f"{path}:{at + 1}: task `{name}` runs runuser with an environment variable in its arguments and no "
                             "`expand_argument_vars: false`; Ansible expands it as root")
    return examined, found


def rule_clobber(root):
    """Flag a `register:` name that a template reads with a default, which the result would replace."""
    top = os.path.join(root, "ansible")
    inputs, examined = {}, 0
    for path in walk(top, (".j2",)):
        examined += 1
        # A name after `.` or `]` is an attribute, such as `result.stdout | default('')`.
        for m in re.finditer(r"(?<![.\w\]\)])([A-Za-z_]\w*)\s*\|\s*default\(", read(path)):
            inputs.setdefault(m.group(1), os.path.relpath(path, root))
    found = []
    for path in walk(top, (".yml", ".yaml")):
        for number, line in enumerate(read(path).splitlines(), 1):
            m = re.match(r"\s*register:\s*([A-Za-z_]\w*)", line)
            if m and m.group(1) in inputs and "lint-ok:" not in line:
                found.append(f"{os.path.relpath(path, root)}:{number}: `register: {m.group(1)}` replaces the input that "
                             f"{inputs[m.group(1)]} reads with a default; rename the registered result")
    return examined, found


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    ap.add_argument("--changed-from", default="")
    ap.add_argument("--changed-to", default="HEAD")
    a = ap.parse_args()
    root = os.path.abspath(a.root)
    rules = [("bool", rule_bool(root)), ("glob", rule_glob(root)), ("lambda", rule_lambda(root)),
             ("alert", rule_alert(root)), ("perms", rule_perms(root)), ("pipefail", rule_pipefail(root, a.changed_from, a.changed_to)),
             ("argv", rule_argv(root, a.changed_from, a.changed_to)),
             ("download", rule_download(root, a.changed_from, a.changed_to)),
             ("secretfile", rule_secretfile(root, a.changed_from, a.changed_to)),
             ("expandvars", rule_expandvars(root)), ("clobber", rule_clobber(root))]
    bad = False
    for name, res in rules:
        if res is None:
            print(f"{name}: skipped (no --changed-from)")
            continue
        examined, found = res
        print(f"{name}: examined {examined}, found {len(found)}")
        for f in found:
            print(f"::error::{f}")
        if found or (examined == 0 and name not in ("pipefail", "argv", "download", "secretfile", "clobber")):
            bad = True
            if examined == 0:
                print(f"::error::{name} examined nothing, so its pass would mean nothing")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
