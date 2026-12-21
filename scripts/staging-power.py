#!/usr/bin/env python3
"""staging-power: start or stop the staging container (CT 249) and its sites on demand.

    scripts/staging-power.py auto|start|stop|status

Run by .github/workflows/staging-power.yml on the LAN runner, every 5 minutes (auto) or on a
dispatch with a forced mode.

SITES. The sites are the entries of ansible/playbooks/files/staging-sites.json, the one list the
node side reads too. Adding a staging site means adding one entry there. Each site has its own
clock: a push newer than the site's start marker starts a MAX_UP_HOURS clock for that site, and
the site is served only while it has pending work and time on its clock. Any other site shows its
placeholder page. The box runs while at least one site is served, and stops when none is.

  pending  portfolio: the `staging` branch differs from `main` outside .github (a squash-merge of
           staging into main, "send it", makes the content equal). dashboard: pete-bot's
           `dashboard-staging` release holds an asset, read without a token.
  push     portfolio: the newest commit on `staging` the sync bot did not write. dashboard: the
           release asset's update time.
  expired  the clock reached MAX_UP_HOURS. The site goes back to its placeholder, and the box stops
           when no other site is served. It stays idle until a newer push.
  merged   nothing is pending. The site resets to its placeholder, and the box stops when no site
           is pending.

THE NODE SIDE. The job signs a 30-minute SSH certificate for the `staging-power` principal. That
role fixes the command to /usr/local/sbin/staging-power on pve03 (vault-config/staging-power.tf),
which accepts only `status`, `clock`, `start`, `start-manual`, `stop`, `teardown`, `sites`, `site-on`, `site-off` and
`site-reset`, and acts only on CT 249.

THE LAST LINE SAYS WHAT WAS EXAMINED. A run that could not read GitHub or the node fails, and
stops nothing. A green run over a read that never happened is the bug this repo keeps shipping.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import pathlib
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
VAULT = os.environ.get("VAULT_ADDR", "https://192.168.50.223:8200").rstrip("/")
CA = os.environ.get("VAULT_CACERT", str(ROOT / "environments/homelab/vault-ca.crt"))
NODE = "192.168.50.10"  # pve03
NODE_KNOWN_HOSTS = os.environ.get("LAB_KNOWN_HOSTS", "/etc/ssh/lab-node-known-hosts")
SSH_ROLE = "staging-power"
SITES_FILE = ROOT / "ansible/playbooks/files/staging-sites.json"
# A site is served for this long after its clock starts, whatever the push times say. A push newer
# than the site's marker starts a fresh clock. The box's own timer on pve03 (staging-reap.timer, the
# node command's `reap` word) stops the box within about 2 minutes of the last clock running out, so
# the 5-minute schedule here is not what keeps it inside the limit. No Discord alert reads the box's
# uptime.
MAX_UP_HOURS = 24.0
# A release site reads a public repository without a token (60 requests an hour per address; a
# 5-minute schedule makes 12 per release site).
SYNC_BOT = "github-actions[bot]"
SYNC_SUBJECT = "Merge main into staging"


class Abort(Exception):
    pass


# ── Decision (pure, tested offline) ───────────────────────────────────────────────────────────

PAGE = 100


def pending_from_files(files: list[dict]) -> bool:
    """True when the staging branch differs from main outside .github.

    The compare call returns one page of at most PAGE files. A full page that shows only .github
    files may hide more on the next page, so it counts as pending: the box stays up, which is the
    safe error."""
    if any(not f.get("filename", "").startswith(".github/") for f in files):
        return True
    return len(files) >= PAGE


def newest_ui_commit(commits: list[dict], on_main: frozenset[str] = frozenset()) -> dict | None:
    """The newest commit on staging that is a UI push: not the sync bot's, and not one already on
    main. `commits` is newest first. The sync merges main into staging, which puts main's own
    commits in the staging history. Counting them let any merge to main start a fresh clock."""
    for c in commits:
        if c.get("sha") in on_main:
            continue
        author = (c.get("author") or {}).get("login", "")
        subject = c.get("commit", {}).get("message", "").splitlines()[0] if c.get("commit") else ""
        if author == SYNC_BOT or subject.startswith(SYNC_SUBJECT):
            continue
        return c
    return None


def load_sites() -> list[dict]:
    """The site list, checked: every entry names its base, source and where to read pending work."""
    sites = json.loads(SITES_FILE.read_text())
    seen = set()
    for site in sites:
        name = site.get("name", "")
        if not name or not all(c.islower() or c.isdigit() or c == "-" for c in name) or name in seen:
            raise Abort(f"{SITES_FILE.name}: bad or repeated site name {name!r}")
        seen.add(name)
        need = ("repo", "branch") if site.get("source") == "branch" else ("repo", "tag") if site.get("source") == "release" else None
        if need is None or not site.get("base") or any(not site.get(k) for k in need):
            raise Abort(f"{SITES_FILE.name}: site {name!r} needs base, source (branch or release) and {need or ('repo',)}")
    if not sites:
        raise Abort(f"{SITES_FILE.name} lists no site")
    return sites


def is_live(marker: int, now: dt.datetime) -> bool:
    """True while the site's clock, started at the epoch `marker`, has time left."""
    return marker > 0 and (now.timestamp() - marker) < MAX_UP_HOURS * 3600


def site_action(pending: bool, push: dt.datetime | None, marker: int, served: bool, now: dt.datetime) -> tuple[str, str]:
    """(action, reason) for one site: on, off, reset or none.

    on     a pending site has a push newer than its marker, and the push is under MAX_UP_HOURS old.
           The node writes a new marker, which starts a fresh clock. A stale push never starts one:
           the clock would expire at once, and the box would start for nothing.
    reset  nothing is pending, so the work is merged. The site goes to its placeholder and its
           marker is removed.
    off    the clock ran out (or never started) while the site shows a build. The marker stays, so
           only a newer push starts the site again.
    none   nothing to change."""
    if not pending:
        if marker > 0 or served:
            return "reset", "nothing is pending, so the work is merged"
        return "none", "nothing pending"
    if push is not None and push.timestamp() > marker and (now - push).total_seconds() < MAX_UP_HOURS * 3600:
        return "on", "a push newer than the site's clock started a fresh %gh clock" % MAX_UP_HOURS
    if is_live(marker, now):
        return "none", "clock running, %.1fh of %gh used" % ((now.timestamp() - marker) / 3600, MAX_UP_HOURS)
    if served:
        return "off", "the %gh clock ran out or never started; the site returns to its placeholder" % MAX_UP_HOURS
    return "none", "idle; waiting for a push newer than its clock"


def box_action(running: bool, actions: list[str], lives: list[bool], pending: list[bool]) -> tuple[str, str]:
    """(action, reason) for the box after the site actions. `lives` is each site's state once its
    action is applied: pending, with time on its clock. action is start, stop, teardown or none."""
    if not running:
        if "on" in actions:
            return "start", "a site has a push newer than its clock"
        return "none", "container stopped; no site has a new push"
    if any(lives):
        return "none", "%d site(s) are served" % sum(lives)
    if not any(pending):
        return "teardown", "no site has pending work, so the work is merged"
    return "stop", "every pending site ran out its clock"


# ── Vault and the node ────────────────────────────────────────────────────────────────────────

def vault(method: str, path: str, body: dict | None = None) -> dict | None:
    token = os.environ.get("VAULT_TOKEN")
    if not token:
        raise Abort("VAULT_TOKEN is not set. Run this from staging-power.yml.")
    req = urllib.request.Request(
        f"{VAULT}/v1/{path}",
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"X-Vault-Token": token, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, context=ssl.create_default_context(cafile=CA), timeout=30) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise Abort(f"Vault answered {err.code} for {method} {path}: {err.read(300).decode(errors='replace')}")
    except (urllib.error.URLError, OSError) as err:
        raise Abort(f"cannot reach Vault for {method} {path}: {err}")


def node(word: str, workdir: pathlib.Path) -> str:
    """Run one word on the node: status, clock, start, stop, teardown, sites, or site-on, site-off
    and site-reset with a site name. Returns the script's one-line answer."""
    assert word.split(" ")[0] in ("status", "clock", "start", "start-manual", "stop", "teardown", "sites", "site-on", "site-off", "site-reset")
    key = workdir / "key"
    if not key.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", SSH_ROLE, "-f", str(key)], check=True)
        signed = vault("POST", f"ssh-client-signer/sign/{SSH_ROLE}", {"public_key": (workdir / "key.pub").read_text().strip()})
        if not signed:
            raise Abort(f"Vault has no SSH role {SSH_ROLE}. Apply vault-config first.")
        (workdir / "key-cert.pub").write_text(signed["data"]["signed_key"].strip() + "\n")
    proc = subprocess.run(
        ["ssh", "-i", str(key), "-o", f"CertificateFile={workdir / 'key-cert.pub'}", "-o", "IdentitiesOnly=yes",
         "-o", f"UserKnownHostsFile={NODE_KNOWN_HOSTS}", "-o", "StrictHostKeyChecking=yes",
         "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", f"root@{NODE}", word],
        capture_output=True, text=True, timeout=180,
    )
    if proc.returncode != 0:
        raise Abort(f"the node refused or failed '{word}' (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()[:300]}")
    out = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    if not out.startswith("staging-249:"):
        raise Abort(f"the node answered '{word}' with an unexpected line: {out[:200]!r}")
    return out


def read_sites(workdir: pathlib.Path) -> dict[str, tuple[int, bool]]:
    """Each site's start marker (epoch seconds, 0 for none) and whether it shows a build, from the
    node's `sites` word: `staging-249: sites portfolio=1700000000:served dashboard=0:idle`.
    A stopped box reports every site idle."""
    out = node("sites", workdir)
    parts = out.split()
    if len(parts) < 2 or parts[1] != "sites":
        raise Abort(f"the node answered 'sites' with an unexpected line: {out[:200]!r}")
    found = {}
    for item in parts[2:]:
        name, _, rest = item.partition("=")
        epoch, _, shown = rest.partition(":")
        if not epoch.isdigit() or shown not in ("served", "idle"):
            raise Abort(f"the node answered 'sites' with an unexpected entry: {item[:80]!r}")
        found[name] = (int(epoch), shown == "served")
    return found


# ── GitHub ────────────────────────────────────────────────────────────────────────────────────

def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def app_token(app_id: str, installation_id: str, pem: str, workdir: pathlib.Path) -> str:
    pem_file = workdir / "app.pem"
    pem_file.write_text(pem.strip() + "\n")
    os.chmod(pem_file, 0o600)
    now = int(dt.datetime.now(dt.timezone.utc).timestamp())
    head = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    body = b64url(json.dumps({"iat": now - 30, "exp": now + 540, "iss": app_id}).encode())
    sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(pem_file)], input=f"{head}.{body}".encode(),
                         capture_output=True, check=True).stdout
    pem_file.unlink()
    jwt = f"{head}.{body}.{b64url(sig)}"
    out = github("POST", f"/app/installations/{installation_id}/access_tokens", jwt, "Bearer",
                 {"repositories": ["pdlabs-portfolio"], "permissions": {"contents": "read"}})
    token = (out or {}).get("token")
    if not token:
        raise Abort("GitHub's token reply held no token.")
    print(f"::add-mask::{token}")
    return token


def github(method: str, path: str, token: str | None, scheme: str = "token", body: dict | None = None, missing_ok: bool = False):
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"{scheme} {token}"
    req = urllib.request.Request(
        "https://api.github.com" + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as err:
        if err.code == 404 and missing_ok:
            return None
        raise Abort(f"GitHub answered {err.code} for {method} {path}: {err.read(200).decode(errors='replace')}")
    except (urllib.error.URLError, OSError) as err:
        raise Abort(f"cannot reach GitHub for {method} {path}: {err}")


def read_branch_state(token: str, repo: str, branch: str) -> tuple[bool, dt.datetime | None, str]:
    cmp_ = github("GET", f"/repos/{repo}/compare/main...{branch}?per_page={PAGE}", token)
    pending = pending_from_files(cmp_.get("files", []))
    commits = github("GET", f"/repos/{repo}/commits?sha={branch}&per_page=30", token)
    main_log = github("GET", f"/repos/{repo}/commits?sha=main&per_page={PAGE}", token)
    ui = newest_ui_commit(commits, frozenset(c["sha"] for c in main_log))
    when = None
    sha = "none in the last 30"
    if ui:
        when = dt.datetime.fromisoformat(ui["commit"]["committer"]["date"].replace("Z", "+00:00"))
        sha = ui["sha"][:7]
    detail = f"compare main...{branch}: status {cmp_.get('status')}, {len(cmp_.get('files', []))} file(s); newest UI commit {sha}"
    return pending, when, detail


def newest_asset_time(release: dict) -> dt.datetime | None:
    """When the release's newest asset was updated, or None when it holds no asset."""
    times = [dt.datetime.fromisoformat(a["updated_at"].replace("Z", "+00:00"))
             for a in release.get("assets", []) if a.get("updated_at")]
    return max(times) if times else None


def read_release_state(repo: str, tag: str) -> tuple[bool, dt.datetime | None, str]:
    """Read a public release, with no token. The site is pending while the release holds an asset,
    and its push time is that asset's update time, so each publish starts a fresh clock. A missing
    release or one with no asset is not pending: there is nothing to serve. Any other failure
    aborts the run."""
    rel = github("GET", f"/repos/{repo}/releases/tags/{tag}", None, missing_ok=True)
    if rel is None:
        return False, None, f"{repo} has no {tag} release"
    when = newest_asset_time(rel)
    n = len(rel.get("assets", []))
    return when is not None, when, f"release {tag} in {repo}: {n} asset(s), newest updated {when.isoformat() if when else 'never'}"


# ── Main ──────────────────────────────────────────────────────────────────────────────────────

def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("auto", "start", "stop", "status"):
        print(f"usage: {argv[0]} auto|start|stop|status", file=sys.stderr)
        return 2
    mode = argv[1]
    for tool in ("ssh", "ssh-keygen") + (("openssl",) if mode == "auto" else ()):
        if not shutil.which(tool):
            print(f"::error title=staging-power::{tool} is not installed on this runner.")
            return 1
    os.umask(0o077)
    workdir = pathlib.Path(tempfile.mkdtemp(prefix="staging-power-", dir=os.environ.get("RUNNER_TEMP")))
    try:
        state = node("status", workdir)
        running = state.endswith("running")
        if mode == "status":
            print(f"staging-power status: examined the node only. {state}")
            return 0
        if mode in ("start", "stop"):
            # A forced start always runs, even on a running box: start-manual is idempotent, and a repeat
            # finishes a start whose site wake failed before the box clock was written.
            if mode == "stop" and not running:
                print(f"staging-power {mode}: examined the node only. {state}. Nothing to do.")
                return 0
            # A forced start has no site marker, so the node writes a box clock and wakes every site.
            after = node("start-manual" if mode == "start" else mode, workdir)
            print(f"staging-power {mode}: forced. before: {state}; after: {after}")
            return 0

        sites = load_sites()
        token = None
        if any(site["source"] == "branch" for site in sites):
            app = vault("GET", "kv/data/services/staging-app")
            if app is None:
                raise Abort("kv/services/staging-app is not seeded, so the staging branch cannot be read. The container was left as it is: " + state)
            data = app["data"]["data"]
            for k in ("app_id", "installation_id", "app_pem"):
                if not str(data.get(k, "")).strip():
                    raise Abort(f"kv/services/staging-app lacks {k}.")
            token = app_token(str(data["app_id"]), str(data["installation_id"]), str(data["app_pem"]), workdir)
        now = dt.datetime.now(dt.timezone.utc)
        marks = read_sites(workdir)
        examined, plan = [], []
        for site in sites:
            if site["source"] == "branch":
                pending, push, detail = read_branch_state(token, site["repo"], site["branch"])
            else:
                pending, push, detail = read_release_state(site["repo"], site["tag"])
            marker, served = marks.get(site["name"], (0, False))
            act, why = site_action(pending, push, marker, served, now)
            examined.append(f"{site['name']}: {detail} (pending={pending}; marker {marker or 'none'}; served={served}) -> {act} ({why})")
            plan.append((site["name"], pending, act, marker, served))
        lives = []
        for name, pending, act, marker, served in plan:
            lives.append(pending and (act == "on" or (act == "none" and is_live(marker, now))))
        box, box_why = box_action(running, [a[2] for a in plan], lives, [a[1] for a in plan])
        done = []
        if box == "start":
            node("start", workdir)
            running = True
        for name, pending, act, marker, served in plan:
            if act == "on":
                node(f"site-on {name}", workdir)
                done.append(f"{name}: on")
            elif act == "reset" or (act == "off" and running):
                node(f"site-{act} {name}", workdir)
                done.append(f"{name}: {act}")
        after = node(box, workdir) if box in ("stop", "teardown") else node("status", workdir)
        print(f"staging-power auto: examined {len(sites)} site(s). " + " | ".join(examined) +
              f". Node before: {state}. Site changes: {', '.join(done) or 'none'}. "
              f"Box decision: {box} ({box_why}). Node after: {after}")
        return 0
    except Abort as err:
        print(f"::error title=staging-power::{err}")
        return 1
    except (subprocess.SubprocessError, OSError) as err:
        print(f"::error title=staging-power::{type(err).__name__}: {err}")
        return 1
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
