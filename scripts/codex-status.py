#!/usr/bin/env python3
"""List which pull requests got a Codex review, and turn Codex findings into a tally by pattern.

Codex posts a comment review as petedio-codex-review[bot]; its first line is the verdict.
This reads GitHub through `gh api`, so it needs a token that can read the repositories.

  scripts/codex-status.py list    [--repos a,b] [--state open|all] [--days N] [--format table|md|json]
  scripts/codex-status.py catalog [--repos a,b] [--cache FILE]   findings tallied by scripts/codex-patterns.json
  scripts/codex-status.py findings REPO PR                        one PR's findings, each matched to a pattern

Status of a PR, newest Codex review first:
  clean         No blocking findings, and the review covers the PR's head.
  findings      Changes requested.
  escalate      Escalate to Pedro.
  stale         A Codex review exists, but of an older head than the PR has now.
  rate-limited  No Codex review, and a comment says Codex was out or rate limited.
  none          No Codex review and no comment about one.
  fault         A Codex review whose first line is no verdict this script knows. It is never read as clean.

Each command prints how many PRs it read, and exits non-zero on an API error or when it read nothing,
so an unreachable repository cannot look like "no reviews" (PET-298).
"""
import argparse
import concurrent.futures as cf
import datetime
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPOS = {
    "petedio-iac": "PeteDio-Labs", "petedio-workspace": "PeteDio-Labs", "petedio-media-iac": "PeteDio-Labs",
    "petedio-media-control": "PeteDio-Labs", "petedio-vault": "petedio-labs", "petedio-pm": "petedio-labs",
    "pete-bot": "petedio-labs", "petedio-usaa": "petedio-labs", "petedio-search": "petedio-labs",
    "pdlabs-portfolio": "petedio-labs", "toonish-ui": "petedio-labs", "llm-gateway": "petedio-labs",
    "docs": "petedio-labs",
}
BOT = "petedio-codex-review[bot]"
LIMITED = re.compile(r"codex (is )?(out|rate.?limited|unavailable)|rate.?limited until|codex quota", re.I)
VERDICT = re.compile(r"^## Codex review: (.+)$", re.M)
FINDING = re.compile(r"^\*\*\[(P\d)\] (.+?)\*\*(?: — (.*))?$", re.M)
ERRORS = []


def gh(path):
    r = subprocess.run(["gh", "api", "--paginate", path], capture_output=True, text=True)
    if r.returncode:
        ERRORS.append(f"{path}: {r.stderr.strip()[:150]}")
        return []
    # --paginate prints one JSON value per page. Decode them in turn, never by editing the text.
    out, dec, i, text = [], json.JSONDecoder(), 0, r.stdout
    try:
        while i < len(text):
            if text[i].isspace():
                i += 1
                continue
            value, i = dec.raw_decode(text, i)
            out.extend(value) if isinstance(value, list) else out.append(value)
    except ValueError:
        ERRORS.append(f"{path}: not JSON")
        return []
    return out


def read_pr(args):
    repo, pr = args
    base = f"repos/{REPOS[repo]}/{repo}"
    reviews = [x for x in gh(f"{base}/pulls/{pr['number']}/reviews?per_page=100") if x["user"]["login"] == BOT]
    comments = gh(f"{base}/issues/{pr['number']}/comments?per_page=100")
    limited = any(LIMITED.search((c.get("body") or "")[:400]) for c in comments)
    return {"repo": repo, "n": pr["number"], "title": pr["title"], "state": "merged" if pr.get("merged_at") else pr["state"],
            "created": pr["created_at"], "head": pr["head"]["sha"],
            "reviews": [{"commit": r["commit_id"], "at": r["submitted_at"], "body": r["body"] or ""} for r in reviews],
            "limited": limited}


def collect(repos, state, days):
    prs = []
    since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).isoformat() if days else ""
    for repo in repos:
        for p in gh(f"repos/{REPOS[repo]}/{repo}/pulls?state={state}&per_page=100"):
            if since and p["created_at"] < since and not (state != "closed" and p["state"] == "open"):
                continue
            prs.append((repo, p))
    with cf.ThreadPoolExecutor(8) as ex:
        return list(ex.map(read_pr, prs))


def status(pr):
    if pr["reviews"]:
        last = max(pr["reviews"], key=lambda r: r["at"])
        m = VERDICT.search(last["body"])
        verdict = (m.group(1) if m else "").lower()
        if last["commit"] != pr["head"]:  # a merged PR whose last push went unreviewed is stale too
            return "stale"
        if verdict.startswith("changes requested"):
            return "findings"
        if verdict.startswith("escalate to pedro"):
            return "escalate"
        if verdict.startswith("no blocking findings"):
            return "clean"
        return "fault"
    return "rate-limited" if pr["limited"] else "none"


def findings_of(body):
    out = []
    for m in FINDING.finditer(body):
        tail = body[m.end():]
        nxt = re.search(r"^(\*\*\[P\d\]|###)", tail, re.M)
        out.append({"sev": m.group(1), "title": m.group(2), "loc": m.group(3) or "", "text": tail[:nxt.start()] if nxt else tail})
    return out


def patterns():
    with open(os.path.join(HERE, "codex-patterns.json"), encoding="utf-8") as fh:
        return json.load(fh)


def match(finding, pats):
    """The first pattern whose text matches the finding's title and body. The title is tried first."""
    for field in (finding["title"], finding["text"]):
        for p in pats:
            if re.search(p["rx"], field, re.I):
                return p
    return None


def cmd_list(a, repos):
    prs = collect(repos, a.state, a.days)
    for p in prs:
        p["status"] = status(p)
    prs.sort(key=lambda p: (p["repo"], -p["n"]))
    if a.format == "json":
        print(json.dumps([{k: p[k] for k in ("repo", "n", "title", "state", "status")} for p in prs], indent=1))
    else:
        sep = "|" if a.format == "md" else "  "
        for p in prs:
            row = [p["repo"], f"#{p['n']}", p["state"], p["status"], p["title"][:60]]
            print((sep + " ").join(row) if a.format == "table" else "| " + " | ".join(row) + " |")
    for p in prs:
        if p["status"] == "fault":
            ERRORS.append(f"{p['repo']}#{p['n']}: the newest Codex review has no verdict this script knows")
    counts = {}
    for p in prs:
        counts[p["status"]] = counts.get(p["status"], 0) + 1
    print(f"read {len(prs)} PRs in {len(repos)} repos ({', '.join(f'{k} {v}' for k, v in sorted(counts.items())) or 'none'})", file=sys.stderr)
    return len(prs)


def cmd_catalog(a, repos):
    if a.cache and os.path.exists(a.cache):
        with open(a.cache, encoding="utf-8") as fh:
            prs = json.load(fh)
    else:
        prs = collect(repos, "all", 0)
        if a.cache and not ERRORS:  # a cache of a partial read would later pass as a complete one
            with open(a.cache, "w", encoding="utf-8") as fh:
                json.dump(prs, fh)
    pats = patterns()
    tally = {p["id"]: {"findings": 0, "prs": set(), "repos": {}} for p in pats}
    other, total, nreviews = [], 0, 0
    for pr in prs:
        for r in pr["reviews"]:
            nreviews += 1
            for f in findings_of(r["body"]):
                total += 1
                p = match(f, pats)
                if p is None:
                    other.append(f"{pr['repo']}#{pr['n']} [{f['sev']}] {f['title']}")
                    continue
                t = tally[p["id"]]
                t["findings"] += 1
                t["prs"].add((pr["repo"], pr["n"]))
                t["repos"][pr["repo"]] = t["repos"].get(pr["repo"], 0) + 1
    print("| Pattern | Findings | PRs | Repos | Rule |\n|---|---|---|---|---|")
    for p in sorted(pats, key=lambda p: -tally[p["id"]]["findings"]):
        t = tally[p["id"]]
        repos_s = ", ".join(f"{k} {v}" for k, v in sorted(t["repos"].items(), key=lambda kv: -kv[1]))
        print(f"| {p['name']} | {t['findings']} | {len(t['prs'])} | {repos_s} | {('`' + p['rule'] + '`') if p['rule'] else 'none: ' + p['why']} |")
    print(f"\nread {len(prs)} PRs, {nreviews} Codex reviews, {total} findings; {len(other)} match no pattern", file=sys.stderr)
    if other:
        print("\nNo pattern yet (add one to scripts/codex-patterns.json, or name why it cannot be linted):")
        for o in other[:40]:
            print(f"- {o}")
        if len(other) > 40:
            print(f"- ... and {len(other) - 40} more")
    return len(prs)


def cmd_findings(a, repos):
    pr = read_pr((a.repo, {"number": a.pr, "title": "", "state": "open", "created_at": "", "head": {"sha": ""}}))
    pats = patterns()
    n = 0
    for r in pr["reviews"]:
        for f in findings_of(r["body"]):
            n += 1
            p = match(f, pats)
            tag = (p["id"] + (f" -> rule {p['rule']}" if p["rule"] else " (judgment)")) if p else "NEW PATTERN: add one to scripts/codex-patterns.json and docs/codex-findings.md"
            print(f"[{f['sev']}] {f['title']}\n    {f['loc']}\n    {tag}")
    print(f"read {a.repo}#{a.pr}: {len(pr['reviews'])} Codex reviews, {n} findings", file=sys.stderr)
    if not pr["reviews"]:
        print(f"no Codex review on {a.repo}#{a.pr} yet")
    return 1  # the PR was read; no review is a result, not a failure


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("list", "catalog"):
        s = sub.add_parser(name)
        s.add_argument("--repos", default=",".join(REPOS))
        if name == "list":
            s.add_argument("--state", default="open", choices=["open", "closed", "all"])
            s.add_argument("--days", type=int, default=14, help="PRs opened in the last N days; 0 for all")
            s.add_argument("--format", default="table", choices=["table", "md", "json"])
        else:
            s.add_argument("--cache", default="")
    s = sub.add_parser("findings")
    s.add_argument("repo", choices=sorted(REPOS))
    s.add_argument("pr", type=int)
    a = ap.parse_args()
    repos = a.repos.split(",") if hasattr(a, "repos") else []
    bad = [r for r in repos if r not in REPOS]
    if bad:
        print(f"::error::unknown repo {bad}", file=sys.stderr)
        return 2
    n = {"list": cmd_list, "catalog": cmd_catalog, "findings": cmd_findings}[a.cmd](a, repos)
    for e in ERRORS[:10]:
        print(f"::error::{e}", file=sys.stderr)
    if ERRORS or n == 0:
        if n == 0:
            print("::error::read 0 PRs, so a clean listing would mean nothing", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
