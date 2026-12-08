#!/usr/bin/env python3
"""GitHub calls for terraform-plan-pr.yml (PET-866), using python3 and urllib.

The homelab runner has no `gh` (plane-reconcile.yml records the exit-127 failure), and python3 is
already required by lab-action.yml. Reads GH_TOKEN and GH_REPO from the environment.

  find-pr    HEAD_SHA PAYLOAD_PR   writes number=, skip= to $GITHUB_OUTPUT
  base-ok    BASE_SHA              exit 0 when main contains BASE_SHA
  head-sha   PR_NUMBER             prints the PR head SHA
  upsert     PR_NUMBER FILE [--update-only] [--mark NAME]
                                   creates or updates the bot's marked comment (default mark:
                                   terraform-plan-comment; pr-touch.yml uses --mark pr-touch)
  set-status HEAD_SHA STATE DESCRIPTION
                                   sets the `destroy-gate` commit status (pending, success or failure)
  destroy-gate PR_NUMBER HEAD_SHA
                                   reads the plan comment, sets commit status `destroy-gate` on
                                   HEAD_SHA (failure when the plan removes resources and the PR
                                   body has no `Destroy-ok: <reason>` line), exit 1 on failure
"""
import json
import os
import re
import sys
import urllib.request

MARK = "<!-- terraform-plan-comment -->"
DESTROY_OK = re.compile(r"^\s*Destroy-ok:\s*(\S.*)$", re.M | re.I)
LIMIT = 60000  # GitHub rejects a comment body over 65,536 characters.


def api(method, path, body=None):
    req = urllib.request.Request(
        f"https://api.github.com/repos/{os.environ['GH_REPO']}/{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}",
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def out(key, value):
    with open(os.environ["GITHUB_OUTPUT"], "a") as f:
        f.write(f"{key}={value}\n")


def find_pr(head, payload_pr):
    prs = [p for p in api("GET", f"commits/{head}/pulls")
           if p["state"] == "open" and p["head"]["sha"] == head
           and (not payload_pr or str(p["number"]) == str(payload_pr))]
    if not payload_pr:
        prs = [p for p in prs if p["base"]["ref"] == "main"]
    if not prs:
        # The head moved or the PR closed while this run queued. Nothing was examined.
        print(f"No open PR has head {head} (it moved or closed): nothing was planned and nothing was examined.")
        out("skip", "true")
        return 0
    n, base = prs[0]["number"], prs[0]["base"]["ref"]
    if base != "main":
        print(f"PR {n} targets {base}, not main: nothing was planned and nothing was examined.")
        out("skip", "true")
        return 0
    out("number", n)
    out("skip", "false")
    return 0


def all_comments(n):
    page, found = 1, []
    while True:
        batch = api("GET", f"issues/{n}/comments?per_page=100&page={page}")
        found += batch
        if len(batch) < 100:
            return found
        page += 1


def upsert(n, path, update_only=False, mark=MARK):
    body = open(path).read()
    if len(body) > LIMIT:
        body = body[:LIMIT] + "\n\n_Comment cut at the GitHub size limit. Run the plan locally for the rest._"
    body = f"{mark}\n{body}"
    mine = [c for c in all_comments(n)
            if c["user"]["login"] == "github-actions[bot]" and c["body"].startswith(mark)]
    if mine:
        api("PATCH", f"issues/comments/{mine[0]['id']}", {"body": body})
    elif update_only:
        print(f"No earlier plan comment on PR {n}, so none was posted.")
        return 0
    else:
        api("POST", f"issues/{n}/comments", {"body": body})
    print(f"Commented on PR {n}.")
    return 0


def destroy_gate(n, head):
    """Set the `destroy-gate` commit status on the PR head, where the merge desk reads checks.

    A `workflow_run` check lands on main's commit, so it would never show on the PR. The status
    is set on HEAD_SHA instead. It reads the plan comment this workflow posted for that head.
    Nothing to judge (no plan comment for this head) sets nothing.
    """
    plan = [c for c in all_comments(n)
            if c["user"]["login"] == "github-actions[bot]" and c["body"].startswith(MARK)]
    # Only the plan job writes this phrase. A refused, error or no-plan comment names the head too,
    # and must never read as a judged plan.
    if not plan or f"Plan of the merge of this pull request (head `{head[:7]}`)" not in plan[0]["body"]:
        print(f"No plan comment names head {head[:7]}, so the destroy gate has nothing to judge.")
        return 0
    removes = "This plan removes" in plan[0]["body"]
    m = DESTROY_OK.search(api("GET", f"pulls/{n}").get("body") or "")
    if not removes:
        state, desc = "success", "The plan removes no resources."
    elif m:
        state, desc = "success", "Plan removes resources; PR body gives a Destroy-ok reason."
    else:
        state, desc = "failure", "Plan removes resources; add 'Destroy-ok: <reason>' to the PR body."
    api("POST", f"statuses/{head}", {"state": state, "context": "destroy-gate", "description": desc})
    print(f"destroy-gate {state} on {head[:7]}: {desc}")
    return 1 if state == "failure" else 0


def main():
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "find-pr":
        return find_pr(args[0], args[1] if len(args) > 1 else "")
    if cmd == "base-ok":
        status = api("GET", f"compare/{args[0]}...main")["status"]
        ok = status in ("identical", "ahead")
        print(f"base parent {args[0]} vs main: {status}")
        return 0 if ok else 1
    if cmd == "head-sha":
        print(api("GET", f"pulls/{args[0]}")["head"]["sha"])
        return 0
    if cmd == "upsert":
        if "--mark" in args and args.index("--mark") + 1 >= len(args):
            print("--mark needs a name")
            return 2
        mark = f"<!-- {args[args.index('--mark') + 1]} -->" if "--mark" in args else MARK
        return upsert(args[0], args[1], "--update-only" in args, mark)
    if cmd == "set-status":
        api("POST", f"statuses/{args[0]}", {"state": args[1], "context": "destroy-gate", "description": args[2][:140]})
        print(f"destroy-gate {args[1]} on {args[0][:7]}: {args[2]}")
        return 0
    if cmd == "destroy-gate":
        return destroy_gate(args[0], args[1])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
