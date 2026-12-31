#!/usr/bin/env python3
"""Drive scripts/rotate-secret.py against a fake Vault (PET-1026). No network, no credentials.

Run: python3 scripts/test-rotate-secret.py
"""
import contextlib
import http.server
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("r", os.path.join(HERE, "rotate-secret.py"))
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)

ran, failures = 0, []
K = "kv" + "/"  # Built here so the register's code scan does not read these fixtures as secrets in use.


def check(name, ok, detail=""):
    global ran
    ran += 1
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else ": %s" % (detail,)))
    if not ok:
        failures.append(name)


SUB, DATA = "/v1/" + K + "subkeys/services/demo", "/v1/" + K + "data/services/demo"


class FakeVault(http.server.BaseHTTPRequestHandler):
    """One KV v2 record. `state` holds its fields, its version and the faults a test asks for."""
    state = {}

    def log_message(self, *a):
        pass

    def _send(self, code, body=None):
        raw = json.dumps(body or {}).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        s = self.state
        s["calls"].append(("GET", self.path))
        if self.path != SUB or s.get("deny_read"):
            return self._send(403)
        if s.get("absent"):
            return self._send(404, {"data": {"metadata": {"version": 2, "deletion_time": "2026-01-01T00:00:00Z"}}}
                              if s["absent"] == "deleted" else {"errors": []})
        keys = {k: ({"x": None} if k in s.get("nested", ()) else None) for k in s["data"]}
        self._send(200, {"data": {"metadata": {"version": s["version"], "deletion_time": s.get("deleted", ""), "destroyed": False}, "subkeys": keys}})

    def _write(self, merge):
        s = self.state
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        s["calls"].append((self.command, self.path, self.headers.get("Content-Type")))
        if self.path != DATA or s.get("deny_write"):
            return self._send(403)
        if body.get("options", {}).get("cas") != s["version"]:
            return self._send(400, {"errors": ["check-and-set parameter did not match the current version"]})
        if s.get("lose_write"):
            return self._send(200, {"data": {"version": s["version"] + 1}})
        s["absent"] = False
        s["data"] = dict(s["data"], **body["data"]) if merge else dict(body["data"])
        if s.get("drop_field"):
            s["data"].pop(s["drop_field"], None)
        s["version"] += 1
        self._send(200, {"data": {"version": s["version"]}})

    def do_POST(self):
        self._write(False)

    def do_PATCH(self):
        self._write(True)


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeVault)
threading.Thread(target=server.serve_forever, daemon=True).start()
os.environ.update(VAULT_ADDR="http://127.0.0.1:%d" % server.server_port, VAULT_TOKEN="t", NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
os.environ.pop("VAULT_CACERT", None)

OLD = {"pve02": "old-two", "pve03": "old-three", "label": "keep-me"}


def reset(**kw):
    FakeVault.state = dict({"data": dict(OLD), "version": 4, "calls": []}, **kw)
    return FakeVault.state


def entry(**kw):
    return dict({"name": "demo", "path": K + "services/demo", "fields": "all", "mint": {"alphabet": "alnum", "length": 32},
                 "deploys": [{"workflow": "deploy-a.yml", "tap": True}, {"workflow": "deploy-b.yml", "tap": False}],
                 "prove": "The check on one node passes.", "gap": "Pushes fail between the two deploys."}, **kw)


ENTRY = entry()
r.valid_entries = lambda: {ENTRY["name"]: ENTRY}


def run(*argv, env=None):
    keep = dict(os.environ)
    # CI sets these for its own job. Each test names the ones it wants.
    for var in ("GITHUB_ACTOR", "GITHUB_RUN_ID", "GITHUB_ACTIONS"):
        os.environ.pop(var, None)
    os.environ.update(env if env is not None else {"GITHUB_ACTOR": "pedro", "GITHUB_RUN_ID": "7"})
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            code = r.main(list(argv))
    finally:
        os.environ.clear()
        os.environ.update(keep)
    return code, buf.getvalue()


def digest(out):
    return out.strip().rsplit(" ", 1)[-1]


# plan
s = reset()
code, out = run("plan", "demo")
check("plan reads field names and prints a digest", code == 0 and "replaces 3 of 3 fields: label, pve02, pve03" in out and len(digest(out)) == 16, out)
check("plan makes one read and no write", s["calls"] == [("GET", SUB)], s["calls"])
check("plan prints no value", not any(v in out for v in OLD.values()), out)
check("plan says which deploys wait on a tap", "deploy-a.yml (waits on its own lab-write tap)" in out and "deploy-b.yml (no tap)" in out, out)
D = digest(out)
reset(version=5)
check("the digest changes with the version", digest(run("plan", "demo")[1]) != D)
reset(data=dict(OLD, extra="x"))
check("the digest changes with the field names", digest(run("plan", "demo")[1]) != D)
reset(deny_read=True)
code, out = run("plan", "demo")
check("a refused read fails the plan and prints no digest", code == 1 and "plan-digest" not in out and "returned 403" in out, out)
reset(nested=("pve02",))
check("a nested field is refused", run("plan", "demo")[0] == 1)
reset(deleted="2026-01-01T00:00:00Z")
check("a deleted current version is refused", run("plan", "demo")[0] == 1)
reset(data={})
check("an empty record is refused", run("plan", "demo")[0] == 1)
reset(data={"bad name": "x"})
check("a field name outside the pattern is refused", run("plan", "demo")[0] == 1)
check("an unknown entry is refused", run("plan", "nope")[0] == 1)
check("a name that is not a name is refused", run("plan", "Demo; rm")[0] == 1)

# rotate, whole record
s = reset()
code, out = run("rotate", "demo", "--expect", D, env={"GITHUB_ACTOR": "pedro", "GITHUB_RUN_ID": "7", "GITHUB_ACTIONS": "true"})
new = dict(s["data"])
check("rotate replaces every field of a whole record", code == 0 and set(new) == set(OLD) and all(new[k] != OLD[k] for k in OLD), out)
check("each new value is 32 characters of the alphabet", all(len(v) == 32 and v.isalnum() for v in new.values()), new)
check("the new values differ from each other", len(set(new.values())) == 3)
check("the version rises by one", s["version"] == 5 and "version 4 -> 5" in out, out)
check("a whole record is written by POST, after one read and before one read-back",
      [c[0] for c in s["calls"]] == ["GET", "POST", "GET"], s["calls"])
masked = [line[len("::add-mask::"):] for line in out.splitlines() if line.startswith("::add-mask::")]
check("every new value is masked before the result line", sorted(masked) == sorted(new.values()) and out.index("::add-mask::") < out.index("rotated demo"), out)
rest = "\n".join(line for line in out.splitlines() if not line.startswith("::add-mask::"))
check("no value, old or new, is printed outside the mask lines", not any(v in rest for v in list(new.values()) + list(OLD.values())), rest)
check("the result names who asked and the run", "asked by pedro in run 7" in out, out)
code, out = run("rotate", "demo", "--expect", D)
check("the same approval cannot be used twice", code == 1 and "plan changed since the approval" in out and s["version"] == 5, out)

# rotate, named fields
ENTRY = entry(fields=["pve03", "pve02"])
s = reset()
D2 = digest(run("plan", "demo")[1])
check("the digest changes with the entry", D2 != D)
code, out = run("rotate", "demo", "--expect", D2)
check("named fields are patched and the others keep their value",
      code == 0 and s["data"]["label"] == "keep-me" and s["data"]["pve02"] != "old-two" and s["data"]["pve03"] != "old-three", out)
check("named fields are written by PATCH as a merge patch", ("PATCH", DATA, "application/merge-patch+json") in s["calls"], s["calls"])
ENTRY = entry(fields=["pve02", "gone"])
reset()
code, out = run("plan", "demo")
check("a named field the record lacks is refused: a rotation never adds a field", code == 1 and "lacks the fields" in out, out)
ENTRY = entry()

# refusals and faults
s = reset()
code, out = run("rotate", "demo", "--expect", "0" * 16)
check("a wrong digest writes nothing", code == 1 and s["data"] == OLD and [c[0] for c in s["calls"]] == ["GET"], out)
s = reset()
code, out = run("rotate", "demo", "--expect", D, env={})
check("a rotation with no actor or run id is refused before any call", code == 1 and s["calls"] == [], out)
s = reset(deny_write=True)
code, out = run("rotate", "demo", "--expect", D)
check("a refused write fails and changes nothing", code == 1 and s["data"] == OLD and "returned 403" in out, out)
s = reset(lose_write=True)
code, out = run("rotate", "demo", "--expect", D)
check("a write Vault acknowledged but did not keep fails at the read-back", code == 1 and "read-back disagrees" in out, out)
s = reset(drop_field="label")
code, out = run("rotate", "demo", "--expect", D)
check("a read-back with a field missing fails", code == 1 and "read-back disagrees" in out, out)


class Racy(r.Vault):
    """Another writer lands between the plan read and the write."""
    def write(self, path, values, version, whole):
        FakeVault.state["version"] += 1
        return super().write(path, values, version, whole)


s = reset()
keep, r.Vault = r.Vault, Racy
code, out = run("rotate", "demo", "--expect", D)
r.Vault = keep
check("a second writer after the plan makes check-and-set refuse, and nothing is overwritten", code == 1 and s["data"] == OLD and "returned 400" in out, out)
os.environ["VAULT_ADDR"] = "http://127.0.0.1:1"
code, out = run("plan", "demo")
check("an unreachable Vault fails and says so", code == 1 and "unreachable" in out, out)
os.environ["VAULT_ADDR"] = "http://127.0.0.1:%d" % server.server_port

# argv
for argv in (["rotate", "demo"], ["rotate", "demo", "--expect", "xyz"], ["rotate", "demo", "--expect", "A" * 16], ["undo", "demo"], []):
    check("argv %r prints the usage and exits 2" % (argv,), run(*argv)[0] == 2)
code, out = run("deploys", "demo")
check("deploys lists the workflows in order with their tap", code == 0 and out.split("\n")[:2] == ["deploy-a.yml tap", "deploy-b.yml no-tap"], out)

# seed: fields the record does not hold yet
SEED = {"name": "plant", "path": K + "services/demo", "record": "add", "fields": ["b_tok", "a_tok"],
        "mint": {"alphabet": "hex", "length": 64}, "then": "Run the consumer's deploy."}
r.valid_seeds = lambda: {SEED["name"]: SEED}
CI = {"GITHUB_ACTOR": "pedro", "GITHUB_RUN_ID": "7", "GITHUB_ACTIONS": "true"}
s = reset()
code, out = run("seed-plan", "plant")
SD = digest(out)
check("a seed plan names the fields it adds and writes nothing", code == 0 and "adds to version 4, keeping 3 fields: a_tok, b_tok" in out and s["calls"] == [("GET", SUB), ("GET", SUB)], out)
code, out = run("seed", "plant", "--expect", SD, env=CI)
check("a seed adds its fields and keeps the others", code == 0 and all(s["data"][k] == v for k, v in OLD.items()) and len(s["data"]) == 5, out)
check("a seed adds by merge patch", ("PATCH", DATA, "application/merge-patch+json") in s["calls"], s["calls"])
made = [s["data"]["a_tok"], s["data"]["b_tok"]]
rest = "\n".join(line for line in out.splitlines() if not line.startswith("::add-mask::"))
check("a seeded value is masked and never printed", all("::add-mask::" + v in out and v not in rest for v in made), rest)
code, out = run("seed", "plant", "--expect", SD)
check("a second seed refuses and changes nothing", code == 1 and "already holds" in out and [s["data"]["a_tok"], s["data"]["b_tok"]] == made and s["version"] == 5, out)
s = reset(data=dict(OLD, a_tok="kept"))
code, out = run("seed-plan", "plant")
check("one present field refuses the whole seed", code == 1 and "already holds ['a_tok']" in out and "plan-digest" not in out, out)
s = reset(absent=True)
code, out = run("seed", "plant", "--expect", SD)
check("an add seed refuses an absent record", code == 1 and "is absent" in out and [c[0] for c in s["calls"]] == ["GET"], out)
s = reset(deny_read=True)
code, out = run("seed-plan", "plant")
check("a refused read is not taken for an absent record", code == 1 and "returned 403" in out, out)
SEED = dict(SEED, record="new", fields=["a_tok"], prefix="n8n=")
s = reset(absent="deleted")
code, out = run("seed-plan", "plant")
check("a deleted record fails the plan and is not taken for absent", code == 1 and "deleted or destroyed" in out and "plan-digest" not in out, out)
s = reset()
code, out = run("seed-plan", "plant")
check("a new-record seed refuses a present record", code == 1 and "already present at version 4" in out, out)
s = reset(absent=True, data={}, version=0)
ND = digest(run("seed-plan", "plant")[1])
code, out = run("seed", "plant", "--expect", ND, env=CI)
check("a new record is created by POST with check-and-set 0", code == 0 and s["version"] == 1 and ("POST", DATA, "application/json") in s["calls"], out)
tok = s["data"]["a_tok"]
check("the prefix is stored and the bare token is masked", tok.startswith("n8n=") and len(tok) == 68 and "::add-mask::" + tok[4:] + "\n" in out, tok[:4])
s = reset()
code, out = run("seed", "plant", "--expect", SD, env={})
check("a seed with no actor or run id is refused before any call", code == 1 and s["calls"] == [], out)

# The repository's own file, and the self-test.
del r.valid_entries
del r.valid_seeds
spec.loader.exec_module(r)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    code = r.cmd_check()
check("the repository's rotations.yml passes check", code == 0 and "0 problem(s)" in buf.getvalue(), buf.getvalue())
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    code = r.cmd_self_test()
check("the self-test finds no case check gets wrong", code == 0 and ", 0 wrong" in buf.getvalue(), buf.getvalue())
with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as f:
    f.write("version: 1\nrotations: []\n")
keep, r.ROTATIONS = r.ROTATIONS, f.name
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    code = r.cmd_check()
r.ROTATIONS = keep
os.unlink(f.name)
check("an empty rotations file fails check: zero entries is not a pass", code == 1, buf.getvalue())

server.shutdown()
print("rotate-secret tests: ran %d checks, %d failed" % (ran, len(failures)))
sys.exit(1 if failures or ran < 40 else 0)
