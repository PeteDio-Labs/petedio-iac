#!/usr/bin/env bash
# vault-admin-environment-check.sh: stop vault-config-protected-apply.yml unless the `vault-admin`
# environment exists and has a required reviewer (PET-1028).
#
# The apply role in Vault is bound to that environment, and the environment's reviewer is the tap.
# GitHub creates a missing environment the first time a job names it, with no protection, so an
# environment nobody set up would mint the token with no approval. Exit 0 only after reading at
# least one reviewer. Needs GH_TOKEN (the job's token, with `actions: read`) and GITHUB_REPOSITORY.
set -euo pipefail
: "${GH_TOKEN:?}" "${GITHUB_REPOSITORY:?}"
api="${GITHUB_API_URL:-https://api.github.com}/repos/${GITHUB_REPOSITORY}/environments/vault-admin"
body="$(curl -sS -m 20 -w '\n%{http_code}' -H "Authorization: Bearer ${GH_TOKEN}" -H "Accept: application/vnd.github+json" "$api")" \
  || { echo "ABORT: could not reach GitHub to read the vault-admin environment. Nothing was minted."; exit 1; }
code="${body##*$'\n'}"
[ "$code" = "200" ] || { echo "ABORT: reading the vault-admin environment answered HTTP ${code}. It must exist, with Pedro as required reviewer, before this workflow runs. Nothing was minted."; exit 1; }
printf '%s' "${body%$'\n'*}" | python3 -c '
import json, sys
env = json.load(sys.stdin)
rules = env.get("protection_rules") or []
reviewers = [r.get("reviewer", {}).get("login") or r.get("reviewer", {}).get("slug") or "?"
             for rule in rules if rule.get("type") == "required_reviewers" for r in rule.get("reviewers") or []]
policy = env.get("deployment_branch_policy")
print("vault-admin environment: read %d protection rule(s), %d required reviewer(s): %s; branch policy: %s"
      % (len(rules), len(reviewers), ", ".join(reviewers) or "none", json.dumps(policy)))
if not reviewers:
    print("ABORT: the vault-admin environment has no required reviewer, so the apply would run with no tap. Nothing was minted.")
    sys.exit(1)
if not policy:
    print("ABORT: the vault-admin environment allows every branch. Limit it to main. Nothing was minted.")
    sys.exit(1)
'
