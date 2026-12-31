#!/usr/bin/env python3
"""rotate-secret.py: replace a token the lab mints for itself, without the Mac (PET-1026).

secrets/rotations.yml lists each such token: its Vault record, the fields to replace, how to
mint a value, and the deploy workflows that carry the record to hosts. rotate-secret.yml runs
this script, and Pedro taps once.

The script never reads a secret. It reads the record's field names and version from Vault's
subkeys endpoint, which returns no value, and it writes new values with check-and-set on the
version the plan saw. So the Vault role it runs with holds no read of any secret.

Commands:
  check              offline: validate rotations.yml against the register, the workflow files
                     and the Vault policy in vault-config/rotate-secret.tf. No credentials.
                     Runs on every pull request.
  self-test          prove that check fails on bad rotations files.
  plan NAME          read NAME's field names and version from Vault and print what a rotation
                     would replace and which deploys follow, with a digest. Needs VAULT_ADDR and
                     VAULT_TOKEN (the rotate-secret-plan role).
  rotate NAME --expect D
                     mint and write. Refuses unless the plan digest still equals D. Needs the
                     rotate-secret role.
  deploys NAME       print NAME's deploy workflows, one per line as `<file> <tap|no-tap>`.
  seed-plan NAME     NAME is a `seeds` entry. Say which fields a seed would add, with a digest.
                     It fails when any of them is present.
  seed NAME --expect D
                     mint and add the fields. It never replaces one. Needs the rotate-secret role.

There is no undo, by design. Each consumer reads the record when its deploy runs, so a host
keeps its old value until then. If a rotation's deploys fail, the hosts still agree with each
other; run the deploys again. A way back would need this role to read old values.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import ssl
import string
import sys
import urllib.error
import urllib.request

import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ROTATIONS = os.environ.get("ROTATE_ROTATIONS") or os.path.join(REPO_ROOT, "secrets", "rotations.yml")
REGISTER = os.path.join(REPO_ROOT, "secrets", "register.yml")
WORKFLOWS = os.path.join(REPO_ROOT, ".github", "workflows")
POLICY_TF = os.path.join(REPO_ROOT, "environments", "homelab", "vault-config", "rotate-secret.tf")

NAME_RE = re.compile(r"[a-z][a-z0-9-]{1,40}\Z")
FIELD_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}\Z")
WORKFLOW_RE = re.compile(r"deploy-[a-z0-9-]+\.yml\Z")
# One mount and one prefix. kv/admin (the root token), kv/iac (what Terraform signs in with) and
# kv/db are never rotated from a runner, and kv/callers has keys.yml.
PATH_RE = re.compile(r"kv/services/[a-z0-9][a-z0-9-]*(/[a-z0-9][a-z0-9-]*)*\Z")
ALPHABETS = {
    "alnum": string.ascii_letters + string.digits,
    "hex": "0123456789abcdef",
    "urlsafe": string.ascii_letters + string.digits + "-_",
}
MIN_LENGTH, MAX_LENGTH = 32, 128
ENTRY_KEYS = {"name", "path", "fields", "mint", "deploys", "prove", "gap"}
MAX_FIELDS = 64
SEED_KEYS = {"name", "path", "record", "fields", "mint", "prefix", "then"}
# `n8n=` in front of a value, for a consumer that reads `caller=token`.
PREFIX_RE = re.compile(r"[a-z0-9-]{1,40}=\Z")


class Fail(Exception):
    pass


# -------------------------------------------------------------------------------------- offline

def load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as e:
        raise Fail(f"cannot read {path}: {e}")
    if not isinstance(data, dict):
        raise Fail(f"{path} is not a mapping")
    return data


def register_paths() -> dict[str, str]:
    """path -> status ('' when live) for every entry in the secrets register."""
    out = {}
    for e in load(REGISTER).get("secrets") or []:
        if isinstance(e, dict) and isinstance(e.get("path"), str):
            out[e["path"]] = str(e.get("status") or "")
    return out


def policy_paths(text: str, name: str) -> dict[str, set[str]] | None:
    """{path: capabilities} of one vault_policy in rotate-secret.tf, or None when it is absent.

    The file is this script's own, in one plain shape: a heredoc of `path "..." { capabilities =
    [...] }` stanzas. Anything else in the heredoc is a problem the caller reports.
    """
    m = re.search(r'resource "vault_policy" "%s" \{.*?<<-?EOT\n(.*?)\n\s*EOT' % re.escape(name), text, re.S)
    if not m:
        return None
    body = "\n".join(line for line in m.group(1).split("\n") if not line.strip().startswith("#"))
    out: dict[str, set[str]] = {}
    rest = body
    for s in re.finditer(r'path "([^"]+)" \{\s*capabilities = \[([^\]]*)\]\s*\}', body):
        out[s.group(1)] = set(re.findall(r'"([a-z]+)"', s.group(2)))
        rest = rest.replace(s.group(0), "", 1)
    if rest.strip():
        out["<unread>"] = {rest.strip()[:60]}
    return out


def mint_problem(mint) -> str | None:
    if not (isinstance(mint, dict) and set(mint) == {"alphabet", "length"} and mint["alphabet"] in ALPHABETS
            and type(mint["length"]) is int and MIN_LENGTH <= mint["length"] <= MAX_LENGTH):
        return f"mint must be {{alphabet: one of {sorted(ALPHABETS)}, length: {MIN_LENGTH} to {MAX_LENGTH}}}"
    return None


def validate_seeds(data: dict, registered: dict[str, str], taken: set[str]) -> tuple[list[str], dict[str, dict]]:
    """Problems, and the valid `seeds` entries by name. `taken` holds the rotation names."""
    problems: list[str] = []
    seeds: dict[str, dict] = {}
    rows = data.get("seeds", [])
    if not isinstance(rows, list):
        return ["seeds must be a list"], {}
    owned: set[tuple[str, str]] = set()
    records: dict[str, str] = {}
    for i, e in enumerate(rows):
        name = e.get("name") if isinstance(e, dict) else None
        if not isinstance(name, str) or not NAME_RE.match(name):
            problems.append(f"seeds[{i}]: each entry is a mapping with a name that matches {NAME_RE.pattern}")
            continue
        bad = []
        extra = sorted(set(e) - SEED_KEYS)
        if extra:
            bad.append(f"unknown keys {extra}")
        path, record, fields = e.get("path"), e.get("record"), e.get("fields")
        if record not in ("new", "add"):
            bad.append("record must be new (the run creates it) or add (it exists, and the run adds fields)")
        if not isinstance(path, str) or not PATH_RE.match(path):
            bad.append(f"path must match {PATH_RE.pattern}")
        else:
            if path not in registered:
                bad.append(f"{path} is not in secrets/register.yml")
            elif registered[path]:
                bad.append(f"{path} is {registered[path]} in the register")
            if path in records and (records[path] != record or record == "new"):
                bad.append(f"{path}: entries share a record only when each one adds to it")
            records[path] = record
        if not (isinstance(fields, list) and fields and len(fields) <= MAX_FIELDS and len(set(map(str, fields))) == len(fields)
                and all(isinstance(f, str) and FIELD_RE.match(f) for f in fields)):
            bad.append("fields must be a list of distinct field names")
        elif isinstance(path, str):
            again = sorted(f for f in fields if (path, f) in owned)
            if again:
                bad.append(f"another entry already mints {again} at {path}")
            owned.update((path, f) for f in fields)
        if mint_problem(e.get("mint")):
            bad.append(mint_problem(e.get("mint")))
        if "prefix" in e and not (isinstance(e["prefix"], str) and PREFIX_RE.match(e["prefix"])):
            bad.append(f"prefix must match {PREFIX_RE.pattern}")
        if not (isinstance(e.get("then"), str) and 10 <= len(e["then"]) <= 400 and e["then"].isprintable()):
            bad.append("then must be one printable sentence")
        if name in taken or name in seeds:
            bad.append("the name appears twice")
        if bad:
            problems += [f"{name}: {b}" for b in bad]
        else:
            seeds[name] = e
    return problems, seeds


def validate(data: dict, registered: dict[str, str], workflows: dict[str, str], tf: str | None) -> tuple[list[str], dict[str, dict]]:
    """Problems, and the valid entries by name."""
    problems: list[str] = []
    entries: dict[str, dict] = {}
    if data.get("version") != 1:
        problems.append("version must be 1")
    rows = data.get("rotations")
    if not isinstance(rows, list) or not rows:
        return problems + ["rotations must be a non-empty list"], {}
    paths: set[str] = set()
    for i, e in enumerate(rows):
        where = f"rotations[{i}]"
        if not isinstance(e, dict):
            problems.append(f"{where} is not a mapping")
            continue
        name = e.get("name")
        if not isinstance(name, str) or not NAME_RE.match(name):
            problems.append(f"{where}: name must match {NAME_RE.pattern}")
            continue
        where = name
        bad = []
        extra = sorted(set(e) - ENTRY_KEYS)
        if extra:
            bad.append(f"unknown keys {extra}")
        path = e.get("path")
        if not isinstance(path, str) or not PATH_RE.match(path):
            bad.append(f"path must match {PATH_RE.pattern}")
        else:
            if path not in registered:
                bad.append(f"{path} is not in secrets/register.yml")
            elif registered[path]:
                bad.append(f"{path} is {registered[path]} in the register")
            if path in paths:
                bad.append(f"{path} appears in two entries")
            paths.add(path)
        fields = e.get("fields")
        if fields != "all" and not (isinstance(fields, list) and fields and len(fields) <= MAX_FIELDS and len(set(fields)) == len(fields)
                                    and all(isinstance(f, str) and FIELD_RE.match(f) for f in fields)):
            bad.append("fields must be the word all, or a list of distinct field names")
        if mint_problem(e.get("mint")):
            bad.append(mint_problem(e.get("mint")))
        deploys = e.get("deploys")
        if not isinstance(deploys, list) or not deploys:
            bad.append("deploys must list at least one workflow; a token nothing deploys is not in use")
        else:
            seen = set()
            for d in deploys:
                if not (isinstance(d, dict) and set(d) == {"workflow", "tap"} and isinstance(d["workflow"], str)
                        and WORKFLOW_RE.match(d["workflow"]) and type(d["tap"]) is bool):
                    bad.append(f"each deploy is {{workflow: deploy-<name>.yml, tap: true or false}}, not {d!r}")
                    continue
                wf = d["workflow"]
                if wf in seen:
                    bad.append(f"{wf} is listed twice")
                seen.add(wf)
                text = workflows.get(wf)
                if text is None:
                    bad.append(f"{wf} is not a file in .github/workflows")
                    continue
                if not re.search(r"^\s*workflow_dispatch:", text, re.M):
                    bad.append(f"{wf} has no workflow_dispatch trigger")
                taps = bool(re.search(r"^\s*environment:\s*lab-write\s*(#.*)?$", text, re.M))
                if taps != d["tap"]:
                    bad.append(f"{wf}: tap is {d['tap']} here, but the workflow {'waits' if taps else 'does not wait'} on lab-write")
        for key in ("prove", "gap"):
            if not (isinstance(e.get(key), str) and 10 <= len(e[key]) <= 400 and e[key].isprintable()):
                bad.append(f"{key} must be one printable sentence")
        if bad:
            problems += [f"{where}: {b}" for b in bad]
        elif name in entries:
            problems.append(f"{where}: the name appears twice")
        else:
            entries[name] = e
    seed_problems, seeds = validate_seeds(data, registered, set(entries))
    problems += seed_problems
    if tf is not None:
        problems += policy_problems(tf, list(entries.values()), list(seeds.values()))
    return problems, entries


def policy_problems(tf: str, rotations: list[dict], seeds: list[dict]) -> list[str]:
    """The Vault policies must grant exactly what the entries need: no path more, none less."""
    p = []
    plan, apply = policy_paths(tf, "rotate_secret_plan"), policy_paths(tf, "rotate_secret")
    if plan is None or apply is None:
        return ["vault-config/rotate-secret.tf does not declare both policies rotate_secret_plan and rotate_secret"]
    sub = {"kv/subkeys/" + e["path"][3:]: {"read"} for e in rotations + seeds}
    want_apply: dict[str, set[str]] = dict(sub)
    # A whole record is written; named fields are patched, so the others are never touched. A seed
    # of a new record gets create alone, so Vault itself refuses to write over one.
    writes = [(e["path"], {"create", "update"} if e["fields"] == "all" else {"patch"}) for e in rotations]
    writes += [(e["path"], {"create"} if e["record"] == "new" else {"patch"}) for e in seeds]
    for path, caps in writes:
        key = "kv/data/" + path[3:]
        want_apply[key] = want_apply.get(key, set()) | caps
    for label, have, want in (("rotate-secret-plan", plan, sub), ("rotate-secret", apply, want_apply)):
        for path in sorted(set(have) | set(want)):
            if have.get(path) != want.get(path):
                p.append(f"policy {label}: path {path} grants {sorted(have.get(path) or []) or 'nothing'}, "
                         f"and rotations.yml needs {sorted(want.get(path) or []) or 'nothing'}")
    return p


def read_workflows() -> dict[str, str]:
    out = {}
    for name in sorted(os.listdir(WORKFLOWS)):
        if name.endswith(".yml"):
            with open(os.path.join(WORKFLOWS, name), encoding="utf-8") as f:
                out[name] = f.read()
    return out


def valid_entries() -> dict[str, dict]:
    try:
        with open(POLICY_TF, encoding="utf-8") as f:
            tf = f.read()
    except OSError as e:
        raise Fail(f"cannot read {POLICY_TF}: {e}")
    problems, entries = validate(load(ROTATIONS), register_paths(), read_workflows(), tf)
    if problems:
        raise Fail("rotations.yml does not pass check: " + "; ".join(problems))
    return entries


def valid_seeds() -> dict[str, dict]:
    entries = valid_entries()  # Fails on any problem in the file, seeds and policies included.
    problems, seeds = validate_seeds(load(ROTATIONS), register_paths(), set(entries))
    if problems:
        raise Fail("rotations.yml does not pass check: " + "; ".join(problems))
    return seeds


def cmd_check() -> int:
    try:
        with open(POLICY_TF, encoding="utf-8") as f:
            tf = f.read()
        registered, workflows = register_paths(), read_workflows()
        data = load(ROTATIONS)
        problems, entries = validate(data, registered, workflows, tf)
        _, seeds = validate_seeds(data, registered, set(entries))
    except (Fail, OSError) as e:
        print(f"rotate-secret check: FAILED: {e}")
        return 1
    for p in problems:
        print(f"  PROBLEM  {p}")
    print(f"rotate-secret check: read {len(entries)} valid entries, {len(seeds)} valid seeds, {len(registered)} register paths and "
          f"{len(workflows)} workflow files, and both policies in rotate-secret.tf: {len(problems)} problem(s)")
    return 1 if problems or not entries else 0


def cmd_self_test() -> int:
    """check must fail on each of these. A checker that passes everything proves nothing."""
    k = "kv" + "/"  # Built here so the register's code scan does not read these fixtures as secrets in use.
    reg = {k + "services/x": "", k + "services/old": "retired", k + "admin/root": ""}
    wfs = {"deploy-a.yml": "on:\n  workflow_dispatch:\njobs:\n  d:\n    environment: lab-write\n",
           "deploy-b.yml": "on:\n  workflow_dispatch:\n"}
    good = {"name": "demo", "path": k + "services/x", "fields": "all", "mint": {"alphabet": "alnum", "length": 32},
            "deploys": [{"workflow": "deploy-a.yml", "tap": True}, {"workflow": "deploy-b.yml", "tap": False}],
            "prove": "The check on one node passes.", "gap": "Pushes fail between the two deploys."}
    stanza = '    path "%s" {\n      capabilities = [%s]\n    }\n'
    sub, data = stanza % (k + "subkeys/services/x", '"read"'), stanza % (k + "data/services/x", '"create", "update"')
    tf = ('resource "vault_policy" "rotate_secret_plan" {\n  policy = <<-EOT\n' + sub + '  EOT\n}\n'
          'resource "vault_policy" "rotate_secret" {\n  policy = <<-EOT\n' + sub + data + '  EOT\n}\n')
    cases = [("the good file", {}, None, True)]
    for label, change in (
        ("a path under the admin prefix", {"path": k + "admin/root"}), ("a path the register lacks", {"path": k + "services/nope"}),
        ("a retired path", {"path": k + "services/old"}), ("a short token", {"mint": {"alphabet": "alnum", "length": 8}}),
        ("an unknown alphabet", {"mint": {"alphabet": "words", "length": 32}}), ("no deploys", {"deploys": []}),
        ("a workflow that is not a file", {"deploys": [{"workflow": "deploy-zz.yml", "tap": False}]}),
        ("a tap flag that disagrees with the workflow", {"deploys": [{"workflow": "deploy-a.yml", "tap": False}]}),
        ("a workflow that is not a deploy", {"deploys": [{"workflow": "keys.yml", "tap": True}]}),
        ("an unknown key", {"undo": True}), ("a bad field name", {"fields": ["a b"]}), ("an empty field list", {"fields": []}),
        ("named fields with a whole-record policy", {"fields": ["a"]}),
    ):
        cases.append((label, change, None, False))
    cases.append(("a policy with one path more", {}, tf.replace(data, data + stanza % (k + "data/services/y", '"read"')), False))
    cases.append(("a policy that can read the secret", {}, tf.replace('"create", "update"', '"create", "update", "read"'), False))
    cases.append(("a policy with text the check cannot read", {}, tf.replace("  EOT\n}\nresource", '    policy = "write"\n  EOT\n}\nresource', 1), False))
    cases.append(("a missing policy", {}, tf.replace("rotate_secret_plan", "other"), False))
    wrong = 0
    for label, change, tf_case, want_ok in cases:
        problems, entries = validate({"version": 1, "rotations": [dict(good, **change)]}, reg, wfs, tf_case or tf)
        ok = not problems and bool(entries)
        if ok != want_ok:
            wrong += 1
            print(f"  WRONG  {label}: check {'passed' if ok else 'failed'}")
    cases_run = len(cases) + 1
    seed = {"name": "plant", "path": k + "services/x", "record": "add", "fields": ["a"], "mint": {"alphabet": "hex", "length": 64},
            "then": "Run the consumer's deploy."}
    for label, rows, want_ok in (
        ("a good seed", [seed], True), ("a seed with an unknown key", [dict(seed, deploys=[])], False),
        ("a seed with no record mode", [dict(seed, record="replace")], False), ("a seed of every field", [dict(seed, fields="all")], False),
        ("a seed under the admin prefix", [dict(seed, path=k + "admin/root")], False), ("a short seed", [dict(seed, mint={"alphabet": "hex", "length": 8})], False),
        ("a prefix with a comma", [dict(seed, prefix="a=b,c=")], False), ("two seeds of one field", [seed, dict(seed, name="other")], False),
        ("two seeds that create one record", [dict(seed, record="new"), dict(seed, name="other", record="new", fields=["b"])], False),
        ("a seed named like a rotation", [dict(seed, name="demo")], False),
    ):
        cases_run += 1
        problems, _ = validate_seeds({"seeds": rows}, reg, {"demo"})
        if (not problems) != want_ok:
            wrong += 1
            print(f"  WRONG  {label}: check {'passed' if not problems else 'failed'}")
    cases_run += 1
    if not validate({"version": 1, "rotations": [good], "seeds": [dict(seed, record="new", path=k + "services/y")]},
                    dict(reg, **{k + "services/y": ""}), wfs, tf)[0]:
        wrong += 1
        print("  WRONG  a seed the policies do not grant: check passed")
    two, _ = validate({"version": 1, "rotations": [good, dict(good, name="other")]}, reg, wfs, tf)
    if not two:
        wrong += 1
        print("  WRONG  two entries for one path: check passed")
    print(f"rotate-secret self-test: ran {cases_run} cases, {wrong} wrong")
    return 1 if wrong else 0


# ---------------------------------------------------------------------------------------- Vault

class Vault:
    def __init__(self) -> None:
        self.addr = os.environ.get("VAULT_ADDR", "").rstrip("/")
        self.token = os.environ.get("VAULT_TOKEN", "")
        if not self.addr or not self.token:
            raise Fail("VAULT_ADDR and VAULT_TOKEN must be set")
        ca = os.environ.get("VAULT_CACERT")
        self.ctx = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()

    def _call(self, method: str, path: str, body: dict | None = None, content_type: str = "application/json",
              read_404: bool = False) -> tuple[int, dict]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{self.addr}/v1/{path}", data=data, method=method, headers={"X-Vault-Token": self.token})
        if data is not None:
            req.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=30) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            # Never the body: an error from a write could echo what was sent. The one exception is a
            # 404 from a subkeys GET, which carries version metadata for a deleted record.
            if read_404 and method == "GET" and e.code == 404:
                try:
                    return e.code, json.loads(e.read() or b"{}")
                except ValueError:
                    raise Fail("Vault answered 404 with a body this script cannot read")
            return e.code, {}
        except (urllib.error.URLError, OSError) as e:
            raise Fail(f"Vault is unreachable: {type(e).__name__}")

    def shape(self, path: str) -> tuple[int, list[str]]:
        """The record's version and field names. No value: subkeys returns null for each leaf."""
        code, j = self._call("GET", "kv/subkeys/" + path[3:])
        if code != 200:
            raise Fail(f"Vault subkeys read of {path} returned {code}")
        d = j.get("data") or {}
        version, keys = (d.get("metadata") or {}).get("version"), d.get("subkeys")
        if type(version) is not int or version < 1 or not isinstance(keys, dict) or not keys:
            raise Fail(f"{path} has no readable version or holds no field")
        if (d.get("metadata") or {}).get("deletion_time") or (d.get("metadata") or {}).get("destroyed"):
            raise Fail(f"{path}: the current version is deleted or destroyed")
        nested = sorted(k for k, v in keys.items() if v is not None)
        if nested:
            raise Fail(f"{path} holds {len(nested)} nested fields; this script replaces plain values only")
        bad = sorted(k for k in keys if not FIELD_RE.match(k))
        if bad or len(keys) > MAX_FIELDS:
            raise Fail(f"{path} holds field names outside {FIELD_RE.pattern}, or more than {MAX_FIELDS} fields")
        return version, sorted(keys)

    def look(self, path: str) -> tuple[int, list[str]]:
        """As shape(), but a record that never existed is version 0 with no field."""
        code, j = self._call("GET", "kv/subkeys/" + path[3:], read_404=True)
        if code == 404:
            if (j.get("data") or {}).get("metadata"):
                raise Fail(f"{path}: the current version is deleted or destroyed. Restore or remove it in Vault first.")
            return 0, []
        return self.shape(path)

    def write(self, path: str, values: dict, version: int, whole: bool) -> int:
        body = {"options": {"cas": version}, "data": values}
        if whole:
            code, j = self._call("POST", "kv/data/" + path[3:], body)
        else:
            code, j = self._call("PATCH", "kv/data/" + path[3:], body, "application/merge-patch+json")
        if code != 200:
            raise Fail(f"Vault write of {path} returned {code}. On 400 another writer changed the record after the plan; "
                       "nothing was written. Dispatch the workflow again.")
        return (j.get("data") or {}).get("version") or 0


def mask(values) -> None:
    """Register each new value with the Actions log masker before anything else can print it."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for v in values:
            print(f"::add-mask::{v}", flush=True)


def compute(entry: dict, version: int, have: list[str]) -> tuple[list[str], str]:
    """The fields a rotation replaces, and the digest the approval is bound to."""
    fields = have if entry["fields"] == "all" else sorted(entry["fields"])
    missing = sorted(set(fields) - set(have))
    if missing:
        raise Fail(f"{entry['path']} lacks the fields {missing}; a rotation replaces a value and never adds a field")
    canon = json.dumps({"entry": entry, "version": version, "fields": fields, "have": have}, sort_keys=True)
    return fields, hashlib.sha256(canon.encode()).hexdigest()[:16]


def describe(entry: dict, version: int, have: list[str], fields: list[str]) -> None:
    print(f"rotate {entry['name']}: {entry['path']} at version {version}")
    print(f"  replaces {len(fields)} of {len(have)} fields: {', '.join(fields)}")
    kept = sorted(set(have) - set(fields))
    print(f"  keeps: {', '.join(kept) if kept else 'none'}")
    print(f"  mints {entry['mint']['length']} characters of {entry['mint']['alphabet']} per field")
    for d in entry["deploys"]:
        print(f"  then dispatches {d['workflow']}" + (" (waits on its own lab-write tap)" if d["tap"] else " (no tap)"))
    print(f"  gap: {entry['gap']}")
    print(f"  prove: {entry['prove']}")


def entry_for(name: str) -> dict:
    if not NAME_RE.match(name):
        raise Fail("the name is not a valid entry name")
    entries = valid_entries()
    if name not in entries:
        raise Fail(f"no entry named {name} in secrets/rotations.yml (it has: {', '.join(sorted(entries))})")
    return entries[name]


def cmd_plan(name: str) -> int:
    entry = entry_for(name)
    version, have = Vault().shape(entry["path"])
    fields, digest = compute(entry, version, have)
    describe(entry, version, have, fields)
    print(f"rotate-secret: read 1 entry and 1 Vault record (field names only). plan-digest {digest}")
    return 0


def cmd_rotate(name: str, expect: str) -> int:
    for var in ("GITHUB_ACTOR", "GITHUB_RUN_ID"):
        if not os.environ.get(var):
            raise Fail(f"{var} is not set; a rotation runs from rotate-secret.yml, which names who asked")
    entry = entry_for(name)
    vault = Vault()
    version, have = vault.shape(entry["path"])
    fields, digest = compute(entry, version, have)
    if digest != expect:
        raise Fail(f"the plan changed since the approval (digest {digest}, approved {expect}). Nothing was written. Dispatch again.")
    alphabet, length = ALPHABETS[entry["mint"]["alphabet"]], entry["mint"]["length"]
    values = {f: "".join(secrets.choice(alphabet) for _ in range(length)) for f in fields}
    mask(values.values())
    if len(set(values.values())) != len(values):
        raise Fail("two minted values are equal; nothing was written")
    wrote = vault.write(entry["path"], values, version, entry["fields"] == "all")
    after, now = vault.shape(entry["path"])
    if wrote != version + 1 or after != version + 1 or now != have:
        raise Fail(f"read-back disagrees: wrote version {wrote}, Vault holds version {after} with {len(now)} fields "
                   f"(expected version {version + 1} with {len(have)}). Read {entry['path']} in the Vault UI before any deploy.")
    print(f"rotated {entry['name']}: {entry['path']} version {version} -> {after}; replaced {len(fields)} fields "
          f"({', '.join(fields)}), {length} characters each; field names read back unchanged")
    print(f"rotate-secret: asked by {os.environ['GITHUB_ACTOR']} in run {os.environ['GITHUB_RUN_ID']}. No value was read or printed.")
    return 0


def cmd_deploys(name: str) -> int:
    for d in entry_for(name)["deploys"]:
        print(f"{d['workflow']} {'tap' if d['tap'] else 'no-tap'}")
    return 0


def seed_for(name: str) -> dict:
    if not NAME_RE.match(name):
        raise Fail("the name is not a valid entry name")
    seeds = valid_seeds()
    if name not in seeds:
        raise Fail(f"no seed named {name} in secrets/rotations.yml (it has: {', '.join(sorted(seeds)) or 'none'})")
    return seeds[name]


def seed_state(entry: dict, vault: Vault) -> tuple[int, list[str], str]:
    """The record's version and field names, and the digest the approval is bound to."""
    path, fields = entry["path"], sorted(entry["fields"])
    version, have = vault.look(path)
    if entry["record"] == "new" and version:
        raise Fail(f"{path} is already present at version {version}. A seed never replaces a value.")
    if entry["record"] == "add" and not version:
        raise Fail(f"{path} is absent. This seed adds to a record that exists.")
    present = sorted(set(fields) & set(have))
    if present:
        raise Fail(f"{path} already holds {present}. A seed never replaces a value; rotate it instead.")
    canon = json.dumps({"seed": entry, "version": version, "have": have}, sort_keys=True)
    return version, have, hashlib.sha256(canon.encode()).hexdigest()[:16]


def cmd_seed_plan(name: str) -> int:
    entry = seed_for(name)
    version, have, digest = seed_state(entry, Vault())
    how = "creates the record" if not version else f"adds to version {version}, keeping {len(have)} fields"
    print(f"seed {entry['name']}: {entry['path']}")
    print(f"  {how}: {', '.join(sorted(entry['fields']))}")
    print(f"  mints {entry['mint']['length']} characters of {entry['mint']['alphabet']} per field")
    print(f"  then: {entry['then']}")
    print(f"rotate-secret: read 1 seed and 1 Vault record (field names only). plan-digest {digest}")
    return 0


def cmd_seed(name: str, expect: str) -> int:
    for var in ("GITHUB_ACTOR", "GITHUB_RUN_ID"):
        if not os.environ.get(var):
            raise Fail(f"{var} is not set; a seed runs from rotate-secret.yml, which names who asked")
    entry = seed_for(name)
    vault = Vault()
    version, have, digest = seed_state(entry, vault)
    if digest != expect:
        raise Fail(f"the plan changed since the approval (digest {digest}, approved {expect}). Nothing was written. Dispatch again.")
    fields = sorted(entry["fields"])
    alphabet, length = ALPHABETS[entry["mint"]["alphabet"]], entry["mint"]["length"]
    values = {f: "".join(secrets.choice(alphabet) for _ in range(length)) for f in fields}
    mask(values.values())  # The token alone, so a later line that drops the prefix stays masked.
    stored = {f: entry.get("prefix", "") + v for f, v in values.items()}
    wrote = vault.write(entry["path"], stored, version, whole=version == 0)
    after, now = vault.shape(entry["path"])
    want = sorted(set(have) | set(fields))
    if wrote != version + 1 or after != version + 1 or now != want:
        raise Fail(f"read-back disagrees: wrote version {wrote}, Vault holds version {after} with {len(now)} fields "
                   f"(expected version {version + 1} with {len(want)}). Read {entry['path']} in the Vault UI before any deploy.")
    print(f"seeded {entry['name']}: {entry['path']} version {after}; added {', '.join(fields)}, {length} characters each")
    print(f"  then: {entry['then']}")
    print(f"rotate-secret: asked by {os.environ['GITHUB_ACTOR']} in run {os.environ['GITHUB_RUN_ID']}. No value was read or printed.")
    return 0


def main(argv: list[str]) -> int:
    try:
        if argv == ["check"]:
            return cmd_check()
        if argv == ["self-test"]:
            return cmd_self_test()
        if len(argv) == 2 and argv[0] == "plan":
            return cmd_plan(argv[1])
        if len(argv) == 2 and argv[0] == "deploys":
            return cmd_deploys(argv[1])
        if len(argv) == 2 and argv[0] == "seed-plan":
            return cmd_seed_plan(argv[1])
        if len(argv) == 4 and argv[0] in ("rotate", "seed") and argv[2] == "--expect" and re.fullmatch(r"[0-9a-f]{16}", argv[3]):
            return (cmd_rotate if argv[0] == "rotate" else cmd_seed)(argv[1], argv[3])
    except Fail as e:
        print(f"rotate-secret: FAILED: {e}")
        return 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
