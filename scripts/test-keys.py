#!/usr/bin/env python3
"""test-keys.py: drive scripts/keys.py against a fake Vault and a fake Cloudflare.

No network and no credentials. It proves the parts a live run cannot show safely:
  - sync creates a token per new agent, writes the one-line header to Vault, and prints no secret
  - a failed Vault write deletes the token it just created
  - sync revokes an agent removed from callers.yml, in Cloudflare and in Vault
  - sync refuses when the plan digest changed after approval
  - rotate keeps a 24-hour overlap, writes the new secret and never calls /refresh
  - sync refuses, changing nothing, when Cloudflare lost a token or holds a stray one
  - reissue repairs a lost token with a fresh 90 days
  - a revoke finishes when Cloudflare already deleted the token
  - an agent name with a trailing newline is refused
  - create reads expires_at back, since the create response need not carry it
  - renew keeps the token id and refuses unless Cloudflare reads back a 90-day expiry
  - two tokens with one name refuse the sync, and a token with no expiry fails the run
  - internal keys: minted at random, never printed, audited, rotated, revoked and listed
Run: python3 scripts/test-keys.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("keys", os.path.join(HERE, "keys.py"))
keys = importlib.util.module_from_spec(spec)
spec.loader.exec_module(keys)

SECRET = "f" * 64
import datetime as _dt
# A creation expiry well short of a renew, so a renew that changes nothing is visible.
CREATED = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
RENEWED = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Fake:
    def __init__(self, fail_vault_write: bool = False, renew_works: bool = True, no_expiry: bool = False) -> None:
        self.no_expiry = no_expiry
        self.renew_works = renew_works
        self.vault: dict[str, dict] = {}   # name -> {"data": ..., "custom": ..., "version": n}
        self.cf: dict[str, dict] = {}      # id -> token
        self.n = 0
        self.fail_vault_write = fail_vault_write
        self.rotate_bodies: list[dict] = []
        self.create_bodies: list[dict] = []
        self.refreshes = 0
        self.grants: str | None = None   # kv/services/barrier-grants
        self.grants_version = 0
        self.grants_code = 200           # 403 before the Vault policy is applied
        self.ivault: dict[str, dict] = {}  # internal keys, kv/callers/internal/<name>

    def __call__(self, method, url, headers, body, ctx):
        if url.startswith("https://vault"):
            return self.vault_call(method, url.split("/v1/", 1)[1], body)
        return self.cf_call(method, url, body)

    def vault_call(self, method, path, body):
        if path == f"{keys.VAULT_MOUNT}/data/{keys.GRANTS_PATH}":
            if self.grants_code != 200:
                return self.grants_code, {}
            if method == "POST":
                if body["options"]["cas"] != self.grants_version:
                    return 400, {}
                self.grants, self.grants_version = body["data"]["grants"], self.grants_version + 1
                return 200, {"data": {"version": self.grants_version}}
            if self.grants is None:
                return 404, {}
            return 200, {"data": {"data": {"grants": self.grants}, "metadata": {"version": self.grants_version}}}
        if f"/{keys.INTERNAL_PREFIX}" in path:
            return self.kv_call(self.ivault, method, path, body,
                                f"{keys.VAULT_MOUNT}/metadata/{keys.INTERNAL_PREFIX}",
                                f"{keys.VAULT_MOUNT}/data/{keys.INTERNAL_PREFIX}")
        meta, data = f"{keys.VAULT_MOUNT}/metadata/{keys.VAULT_PREFIX}", f"{keys.VAULT_MOUNT}/data/{keys.VAULT_PREFIX}"
        if path == f"{keys.VAULT_MOUNT}/data/{keys.CF_CRED_PATH}":
            return 200, {"data": {"data": {"api_token": "cf-token", "account_id": "a" * 32}}}
        if path == meta and method == "LIST":
            return (200, {"data": {"keys": sorted(self.vault)}}) if self.vault else (404, {})
        name = path.rsplit("/", 1)[1]
        if path.startswith(data + "/") and method == "POST":
            if self.fail_vault_write:
                return 403, {}
            e = self.vault.setdefault(name, {"version": 0, "custom": {}})
            e["data"], e["version"] = body["data"], e["version"] + 1
            return 200, {"data": {"version": e["version"]}}
        if path.startswith(meta + "/"):
            if method == "POST":
                self.vault[name]["custom"] = body["custom_metadata"]
                return 204, {}
            if method == "GET":
                e = self.vault.get(name)
                return (200, {"data": {"custom_metadata": e["custom"], "current_version": e["version"]}}) if e else (404, {})
            if method == "DELETE":
                self.vault.pop(name, None)
                return 204, {}
        return 500, {}

    def kv_call(self, store, method, path, body, meta, data):
        if path == meta and method == "LIST":
            return (200, {"data": {"keys": sorted(store)}}) if store else (404, {})
        name = path.rsplit("/", 1)[1]
        if path.startswith(data + "/") and method == "POST":
            if self.fail_vault_write:
                return 403, {}
            e = store.setdefault(name, {"version": 0, "custom": {}})
            e["data"], e["version"] = body["data"], e["version"] + 1
            return 200, {"data": {"version": e["version"]}}
        if path.startswith(meta + "/"):
            if method == "POST":
                store[name]["custom"] = body["custom_metadata"]
                return 204, {}
            if method == "GET":
                e = store.get(name)
                return (200, {"data": {"custom_metadata": e["custom"], "current_version": e["version"]}}) if e else (404, {})
            if method == "DELETE":
                store.pop(name, None)
                return 204, {}
        return 500, {}

    def cf_call(self, method, url, body):
        tail = url.split("/service_tokens", 1)[1]
        if method == "GET" and (tail == "" or tail.startswith("?")):
            return 200, {"success": True, "result": list(self.cf.values()), "result_info": {"total_pages": 1}}
        if method == "POST" and tail == "":
            self.create_bodies.append(body)
            self.n += 1
            t = {"id": f"id{self.n}", "name": body["name"], "client_id": f"cid{self.n}.access",
                 "expires_at": CREATED}
            if self.no_expiry:
                t.pop("expires_at")
            self.cf[t["id"]] = t
            # The documented create response gives created_at and duration, not expires_at.
            out = {k: v for k, v in t.items() if k != "expires_at"}
            return 200, {"success": True, "result": dict(out, client_secret=SECRET, duration=body["duration"])}
        tid = tail.strip("/").split("/")[0]
        if method == "GET" and tid in self.cf:
            t = dict(self.cf[tid])
            if self.no_expiry:
                t.pop("expires_at", None)
            return 200, {"success": True, "result": t}
        if method == "PUT" and tid in self.cf:
            if self.renew_works:
                self.cf[tid]["expires_at"] = RENEWED
            return 200, {"success": True, "result": dict(self.cf[tid])}
        if method == "DELETE":
            if tid not in self.cf:
                return 404, {"success": False, "errors": [{"message": "not found"}]}
            self.cf.pop(tid)
            return 200, {"success": True, "result": {"id": tid}}
        if tail.endswith("/rotate"):
            self.rotate_bodies.append(body)
            return 200, {"success": True, "result": dict(self.cf[tid], client_secret="e" * 64)}
        if tail.endswith("/refresh"):
            self.refreshes += 1  # refresh extends by a year, so keys.py must never call it
            return 500, {"success": False}
        return 500, {"success": False}


CONSUMER = ("    consumer_repo: PeteDio-Labs/thalamus\n    consumer_workflow: deploy.yml\n"
            "    consumer_health_url: http://192.168.50.237:3000/health\n    consumer_field: ask_token_version\n")


def callers(*agents: str, internals: tuple[str, ...] = (), consumer: str = "") -> str:
    body = "version: 1\npeople:\n  - name: pedro\n  - name: sonia\nagents:\n"
    for a in agents:
        body += f"  - name: {a}\n    owner: {'sonia' if a == 'batsy' else 'pedro'}\n"
    if internals:
        body += "internals:\n"
        for i in internals:
            body += f"  - name: {i}\n    owner: pedro\n{consumer}"
    f = tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False)
    f.write(body)
    f.close()
    return f.name


REAL_GRANTS = keys.GRANTS


def run(fake: Fake, path: str, argv: list[str], grants: str = "") -> tuple[int, str]:
    # check reads the real list, as CI does. plan and sync leave it out unless a case names one.
    keys.GRANTS = grants or (REAL_GRANTS if argv[0] == "check" else "")
    keys.CALLERS = path
    keys._request = fake
    out = io.StringIO()
    old = sys.argv
    sys.argv = ["keys.py", *argv]
    try:
        with contextlib.redirect_stdout(out):
            rc = keys.main()
    finally:
        sys.argv = old
    return rc, out.getvalue()


def digest(fake: Fake, path: str, rotate: str | None = None, verb: str = "rotate") -> str:
    rc, out = run(fake, path, ["plan"] + ([f"--{verb}", rotate] if rotate else []))
    assert rc == 0, out
    return out.rsplit("plan-digest ", 1)[1].strip()


def main() -> int:
    os.environ.update(VAULT_ADDR="https://vault.test", VAULT_TOKEN="t")
    os.environ.pop("GITHUB_ACTIONS", None)
    os.environ.pop("GITHUB_OUTPUT", None)
    passed = 0

    # 1. create two agents
    fake, both = Fake(), callers("muse", "batsy")
    rc, out = run(fake, both, ["sync", "--expect", digest(fake, both)])
    assert rc == 0, out
    assert sorted(fake.vault) == ["batsy", "muse"], fake.vault
    hdr = fake.vault["batsy"]["data"]["header"]
    assert " " not in hdr and json.loads(hdr)["cf-access-client-secret"] == SECRET
    assert fake.vault["batsy"]["custom"]["owner"] == "sonia"
    assert SECRET not in out, "sync printed a secret"
    assert "created 2, revoked 0" in out, out
    assert all(b["duration"] == "2160h" for b in fake.create_bodies), fake.create_bodies
    passed += 1

    # 2. a second sync has nothing to do
    rc, out = run(fake, both, ["sync", "--expect", digest(fake, both)])
    assert rc == 0 and "created 0, revoked 0" in out, out
    passed += 1

    # 3. removing batsy revokes it in both places
    one = callers("muse")
    rc, out = run(fake, one, ["sync", "--expect", digest(fake, one)])
    assert rc == 0 and "revoked 1" in out, out
    assert list(fake.vault) == ["muse"] and len(fake.cf) == 1
    passed += 1

    # 4. a stale digest is refused and changes nothing
    stale = digest(fake, one)
    rc, out = run(fake, both, ["sync", "--expect", stale])
    assert rc == 1 and "plan changed" in out and "batsy" not in fake.vault, out
    passed += 1

    # 5. a failed Vault write deletes the new token
    bad = Fake(fail_vault_write=True)
    rc, out = run(bad, one, ["sync", "--expect", digest(bad, one)])
    assert rc == 1 and bad.cf == {}, (out, bad.cf)
    passed += 1

    # 6. rotate keeps a 24-hour overlap and writes the new secret
    rc, out = run(fake, one, ["rotate", "muse", "--expect", digest(fake, one, "muse")])
    assert rc == 0, out
    assert "previous_client_secret_expires_at" in fake.rotate_bodies[0]
    assert json.loads(fake.vault["muse"]["data"]["header"])["cf-access-client-secret"] == "e" * 64
    assert fake.vault["muse"]["custom"]["expires_at"] == CREATED
    assert fake.refreshes == 0, "rotate called /refresh"
    assert "e" * 64 not in out
    passed += 1

    # 7. list reads metadata only and reports each agent
    rc, out = run(fake, one, ["list"])
    assert rc == 0 and "muse: owner pedro, version 2" in out, out
    passed += 1

    # 8. a token deleted in the dashboard: sync refuses and changes nothing; reissue repairs it
    fake.cf.clear()
    before = json.dumps(fake.vault, sort_keys=True)
    rc, out = run(fake, one, ["sync", "--expect", digest(fake, one)])
    assert rc == 1 and "action=reissue name=muse" in out and "nothing changed" in out, out
    assert json.dumps(fake.vault, sort_keys=True) == before and fake.cf == {}
    rc, out = run(fake, one, ["reissue", "muse", "--expect", digest(fake, one, "muse", "reissue")])
    assert rc == 0 and "already absent" in out, out
    assert len(fake.cf) == 1 and fake.vault["muse"]["custom"]["token_id"] in fake.cf
    assert fake.create_bodies[-1]["duration"] == "2160h" and SECRET not in out
    passed += 1

    # 9. a stray agent-* token: sync refuses and leaves it for Pedro to judge
    fake.cf["stray"] = {"id": "stray", "name": "agent-ghost", "client_id": "x.access", "expires_at": ""}
    rc, out = run(fake, one, ["sync", "--expect", digest(fake, one)])
    assert rc == 1 and "agent-ghost" in out and "stray" in fake.cf, out
    fake.cf.pop("stray")
    passed += 1

    # 10. a revoke whose Cloudflare token is already gone still destroys the Vault entry
    fake2, two = Fake(), both
    run(fake2, two, ["sync", "--expect", digest(fake2, two)])
    gone = fake2.vault["batsy"]["custom"]["token_id"]
    fake2.cf.pop(gone)
    rc, out = run(fake2, one, ["sync", "--expect", digest(fake2, one)])
    assert rc == 0 and "revoked 1" in out and "already absent" in out, out
    assert "batsy" not in fake2.vault
    passed += 1

    # 11. a name with a trailing newline is refused
    rc, out = run(fake, one, ["plan", "--rotate", "muse\n"])
    assert rc == 1 and "REFUSED" in out, out
    passed += 1

    # 12. create stored the expiry it read back, not the empty one in the create response
    assert fake.vault["muse"]["custom"]["expires_at"] == CREATED, fake.vault["muse"]
    passed += 1

    # 13. renew keeps id, client id and secret, and records the new expiry
    before = dict(fake.vault["muse"])
    tid = before["custom"]["token_id"]
    rc, out = run(fake, one, ["renew", "muse", "--expect", digest(fake, one, "muse", "renew")])
    assert rc == 0, out
    after = fake.vault["muse"]
    assert after["custom"]["token_id"] == tid and after["custom"]["expires_at"] == RENEWED
    assert after["data"] == before["data"] and after["version"] == before["version"], "renew wrote a new secret"
    passed += 1

    # 14. renew refuses, changing nothing in Vault, when Cloudflare keeps the old expiry
    stuck, sone = Fake(renew_works=False), callers("muse")
    run(stuck, sone, ["sync", "--expect", digest(stuck, sone)])
    md = json.dumps(stuck.vault, sort_keys=True)
    rc, out = run(stuck, sone, ["renew", "muse", "--expect", digest(stuck, sone, "muse", "renew")])
    assert rc == 1 and "action=reissue" in out and json.dumps(stuck.vault, sort_keys=True) == md, out
    passed += 1

    # 15. the reissue plan names what a new token id breaks
    rc, out = run(fake, one, ["plan", "--reissue", "muse"])
    assert rc == 0 and "Terraform apply" in out and "client id" in out, out
    passed += 1

    # 16. two agent-muse tokens: sync refuses before any change
    fake.cf["dup"] = {"id": "dup", "name": "agent-muse", "client_id": "d.access", "expires_at": CREATED}
    before = json.dumps(fake.vault, sort_keys=True)
    rc, out = run(fake, one, ["sync", "--expect", digest(fake, one)])
    assert rc == 1 and "more than one token" in out and json.dumps(fake.vault, sort_keys=True) == before, out
    fake.cf.pop("dup")
    passed += 1

    # 17. a token Cloudflare reports no expiry for is stored, and the run fails loudly
    keys.UNKNOWN_EXPIRY.clear()
    noexp, nb = Fake(no_expiry=True), callers("muse")
    rc, out = run(noexp, nb, ["sync", "--expect", digest(noexp, nb)])
    assert rc == 1 and "no expiry" in out and "muse" in noexp.vault, out
    keys.UNKNOWN_EXPIRY.clear()
    rc, out = run(noexp, nb, ["rotate", "muse", "--expect", digest(noexp, nb, "muse")])
    assert rc == 1 and "no expiry" in out, out
    keys.UNKNOWN_EXPIRY.clear()
    passed += 1

    # 18. sync mints an internal key: random, in Vault, never printed, with an audit line
    fake, cf = Fake(), callers("muse", internals=("gw-shared",))
    os.environ["GITHUB_ACTOR"], os.environ["GITHUB_RUN_ID"] = "pedro-gh", "4242"
    rc, out = run(fake, cf, ["sync", "--expect", digest(fake, cf)])
    # PET-997: the key is minted, but nothing proves a consumer loaded it, so the run is red.
    assert rc == 1 and "no consumer in callers.yml (gw-shared)" in out and "verify-consumer" not in out, out
    keys.NO_CONSUMER.clear()
    tok = fake.ivault["gw-shared"]["data"]["token"]
    assert len(tok) >= 40 and tok not in out, "sync printed the internal key"
    assert "create-internal" not in out and "audit: create internal gw-shared owner pedro actor pedro-gh run 4242" in out, out
    c = fake.ivault["gw-shared"]["custom"]
    assert c["kind"] == "internal" and c["owner"] == "pedro" and c["last_actor"] == "pedro-gh", c
    days = (keys.parse_time(c["expires_at"]) - keys.parse_time(c["created_at"])).days
    assert days == 90, days
    assert sorted(fake.vault) == ["muse"], "an internal key leaked into the edge prefix"
    passed += 1

    # 19. a second sync does nothing, and the plan shows the internal action first
    rc, out = run(fake, cf, ["sync", "--expect", digest(fake, cf)])
    assert rc == 0 and "created 0, revoked 0" in out, out
    fresh = Fake()
    rc, out = run(fresh, cf, ["plan"])
    assert "plan: create-internal gw-shared" in out, out
    passed += 1

    # 20. rotate replaces the value, audits it, prints nothing secret; renew and reissue are refused
    rc, out = run(fake, cf, ["rotate", "gw-shared", "--expect", digest(fake, cf, "gw-shared")])
    assert rc == 1 and fake.ivault["gw-shared"]["version"] == 2 and "no consumer" in out, out
    keys.NO_CONSUMER.clear()
    cfc = callers("muse", internals=("gw-shared",), consumer=CONSUMER)
    rc, out = run(fake, cfc, ["rotate", "gw-shared", "--expect", digest(fake, cfc, "gw-shared")])
    spec_line = [l for l in out.splitlines() if l.startswith("verify-consumer ")]
    assert rc == 0 and len(spec_line) == 1 and fake.ivault["gw-shared"]["version"] == 3, out
    spec = json.loads(spec_line[0].split(" ", 1)[1])
    assert spec["version"] == 3 and spec["field"] == "ask_token_version" and spec["health_url"].endswith("/health"), spec
    new = fake.ivault["gw-shared"]["data"]["token"]
    assert new != tok and new not in out and tok not in out
    assert "audit: rotate internal gw-shared" in out, out
    half = callers("muse", internals=("gw-shared",), consumer="    consumer_repo: PeteDio-Labs/thalamus\n")
    rc, out = run(fake, half, ["check"])
    assert rc == 1 and "consumer_workflow is missing" in out, out
    badurl = callers("muse", internals=("gw-shared",), consumer=CONSUMER.replace("http://192.168.50.237:3000/health", "ftp://x"))
    rc, out = run(fake, badurl, ["check"])
    assert rc == 1 and "consumer_health_url" in out, out
    rc, out = run(fake, cf, ["plan", "--renew", "gw-shared"])
    assert rc == 1 and "only rotate applies" in out, out
    rc, out = run(fake, cf, ["reissue", "gw-shared", "--expect", "x"])
    assert rc == 1 and "only rotate applies" in out, out
    passed += 1

    # 21. removing the entry revokes the key
    rc, out = run(fake, callers("muse"), ["sync", "--expect", digest(fake, callers("muse"))])
    assert rc == 0 and fake.ivault == {} and "audit: revoke internal gw-shared" in out, out
    passed += 1

    # 22. list reports the key, check refuses a name that an agent already uses
    rc, out = run(fake, cf, ["sync", "--expect", digest(fake, cf)])
    rc, out = run(fake, cf, ["list"])
    assert rc == 0 and "internal gw-shared: owner pedro, version 1" in out and "keys list internal: read 1" in out, out
    clash = callers("muse", internals=("muse",))
    rc, out = run(fake, clash, ["check"])
    assert rc == 1 and "same name as an agent" in out, out
    passed += 1

    # 23. a failed Vault write on an internal key fails the run and stores nothing
    bad = Fake(fail_vault_write=True)
    only = callers(internals=("gw-shared",))
    rc, out = run(bad, only, ["sync", "--expect", digest(bad, only)])
    assert rc == 1 and bad.ivault == {} and "REFUSED" in out, out
    os.environ.pop("GITHUB_ACTOR"); os.environ.pop("GITHUB_RUN_ID")
    passed += 1

    # 24. a key with no deadline fails list, and an unlisted odd name is refused
    fake = Fake()
    fake.ivault["gw-shared"] = {"version": 1, "custom": {"owner": "pedro"}, "data": {"token": "x"}}
    rc, out = run(fake, callers(internals=("gw-shared",)), ["list"])
    assert rc == 1 and "FAILED" in out, out
    fake.ivault["Bad::name"] = {"version": 1, "custom": {}, "data": {"token": "x"}}
    rc, out = run(fake, callers(internals=("gw-shared",)), ["plan"])
    assert rc == 1 and "outside" in out, out
    passed += 1

    # 25. in Actions, a mint with no actor or run id is refused and stores nothing
    fake, cf = Fake(), callers(internals=("gw-shared",))
    os.environ["GITHUB_ACTIONS"] = "true"
    rc, out = run(fake, cf, ["sync", "--expect", digest(fake, cf)])
    assert rc == 1 and "anonymous" in out and fake.ivault == {}, out
    os.environ.pop("GITHUB_ACTIONS")
    passed += 1
    # The workflow must forward both variables into the apply container (Codex, PR 792).
    wf = open(os.path.join(HERE, "..", ".github", "workflows", "keys.yml"), encoding="utf-8").read()
    assert "-e GITHUB_ACTOR -e GITHUB_RUN_ID" in wf, "keys.yml does not forward the audit identity"
    passed += 1

    # 27. the stdlib name reader agrees with keys.py's own parse, and an empty prefix is a result
    spec2 = importlib.util.spec_from_file_location("internal_names", os.path.join(HERE, "internal-names.py"))
    inames = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(inames)
    text = ("version: 1\npeople:\n  - name: pedro\nagents:\n  - name: muse\n    owner: pedro\n"
            "internals:  # the minted ones\n  - name: tracerr-pete-bot\n    owner: pedro\n"
            "  - name: search-claude\n    owner: pedro\n    note: \"has - name: inside\"\n"
            "  - name: llm-gateway-shared\n    owner: pedro\n")
    with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as f:
        f.write(text)
    parsed = [i["name"] for i in keys.load_callers(f.name)["internals"]]
    assert inames.internal_names(text) == parsed, (inames.internal_names(text), parsed)
    real = keys.load_callers(keys.CALLERS)
    with open(keys.CALLERS, encoding="utf-8") as fh:
        assert inames.internal_names(fh.read()) == [i["name"] for i in real.get("internals") or []]
    # Any shape the reader cannot prove it reads in full must be refused, never read short.
    base = "version: 1\npeople:\n  - name: pedro\nagents: []\n"
    shapes = ["internals:\n  - name: tracerr-a\n    owner: pedro\n",
              "internals:\n- name: tracerr-a\n  owner: pedro\n",
              "internals: [ {name: tracerr-a, owner: pedro} ]\n",
              "internals:\n  - {name: tracerr-a, owner: pedro}\n",
              "internals:\n  - owner: pedro\n    name: tracerr-a\n",
              'internals:\n  - "name": tracerr-a\n    owner: pedro\n',
              "internals :\n  - name: tracerr-a\n    owner: pedro\n",
              'internals:  # c\n  - name: tracerr-a\n    owner: pedro\n    note: "has - name: x {y}"\n',
              "internals:\r\n  - name: tracerr-a\r\n    owner: pedro\r\n",
              "internals: []\n", "",
              "internals:\n  - name: tracerr-a\n    owner: pedro\nother:\n  - name: zzz\n"]
    refused = 0
    for shape in shapes:
        import yaml as _y
        want = [i["name"] for i in (_y.safe_load(base + shape).get("internals") or [])]
        try:
            got = inames.internal_names(base + shape)
        except ValueError:
            refused += 1
            continue
        assert got == want, f"reader dropped names: {got} vs {want} for {shape!r}"
    assert 0 < refused < len(shapes), refused
    passed += 1

    # 28. the permission list: skipped on 403, written once, and covered by the plan digest
    keys.NO_CONSUMER.clear()  # an earlier case leaves a name behind; a real run is one process
    fake, one = Fake(), callers("muse")
    listed = tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False)
    listed.write("version: 1\nagents:\n  - name: muse\n    grants: {media: read, search: off}\n")
    listed.close()
    fake.grants_code = 403
    rc, out = run(fake, one, ["plan"], listed.name)
    assert rc == 0 and "not applied" in out and "set-grants" not in out, out
    fake.grants_code = 200
    rc, out = run(fake, one, ["plan"], listed.name)
    want = '{"muse":{"media":"read","search":"off"}}'
    assert rc == 0 and f"plan: set-grants 0 {want}" in out, out
    approved = out.rsplit("plan-digest ", 1)[1].strip()
    Path(listed.name).write_text("version: 1\nagents:\n  - name: muse\n    grants: {media: off}\n")
    rc, out = run(fake, one, ["sync", "--expect", approved], listed.name)
    assert rc == 1 and fake.grants is None and not fake.vault, out
    Path(listed.name).write_text("version: 1\nagents:\n  - name: muse\n    grants: {media: read, search: off}\n")
    rc, out = run(fake, one, ["sync", "--expect", approved], listed.name)
    assert rc == 0 and fake.grants == want and "revoked 0" in out, out
    rc, out = run(fake, one, ["plan"], listed.name)
    assert rc == 0 and "already matches" in out and "0 actions" in out, out
    # An approval made before a later sync no longer applies, even for the same file content.
    fake.grants, fake.grants_version = '{"muse":{"media":"off"}}', 2
    rc, out = run(fake, one, ["sync", "--expect", approved], listed.name)
    assert rc == 1 and fake.grants_version == 2, out
    passed += 1

    print(f"test-keys: {passed} of 28 cases passed")
    return 0 if passed == 28 else 1


if __name__ == "__main__":
    sys.exit(main())
