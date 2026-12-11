#!/usr/bin/env bash
# vault-config-ci.sh plan|apply|watch: the steps of .github/workflows/vault-config-apply.yml and
# vault-config-watch.yml.
#
# plan  : terraform plan, then the guard. Writes `digest` and `changes` to $GITHUB_OUTPUT.
# apply : terraform plan again, the guard with EXPECT_DIGEST, then apply the saved plan and plan once
#         more, which must report no changes. Every failure exits non-zero.
# watch : terraform plan without the state lock, then scripts/vault-config-watch.py compares the
#         plan with the names Vault holds. It applies nothing. Exit 1 = a finding, 3 = not proved.
set -euo pipefail
umask 077
# The OIDC token is already short-lived. The provider would otherwise mint a child token, which the policies do not allow.
export TERRAFORM_VAULT_SKIP_CHILD_TOKEN=true
# ⚠ VAULT RATE-LIMITS EVERY CLIENT (quotas.tf, PET-947): 50 requests a second, and a client that goes over is
# refused with 429 for 30 seconds. A plan at Terraform's default of 10 parallel reads went over, and every gated
# apply and watch run after the quota landed failed with "Code: 429" (runs 48176175673 to 48713059650). These
# are the settings the Mac apply passed with on 2026-12-09 (PET-964): one read at a time, and enough retries
# and client time to wait out a 30 second block.
export VAULT_MAX_RETRIES=120
export VAULT_CLIENT_TIMEOUT=300
export TF_CLI_ARGS_plan="-parallelism=1"
export TF_CLI_ARGS_apply="-parallelism=1"
trap 'rm -f /tmp/vc-init.log /tmp/vc-plan.txt /tmp/vc-plan.json /tmp/vc-digest /tmp/vc-guard.txt /tmp/vc-verify.txt /tmp/vc-live.json "$PWD"/tfplan 2>/dev/null' EXIT
MODE="${1:-}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT/environments/homelab/vault-config"
out="${GITHUB_OUTPUT:-/dev/null}"

case "$MODE" in
  plan|apply|watch) ;;
  *) echo "usage: $0 plan|apply|watch" >&2; exit 2 ;;
esac
# The watch only reads, so it takes no state lock: a lock held here would fail an approved apply
# that starts in the same minute.
lock=()
[ "$MODE" != "watch" ] || lock=(-lock=false)

# Before Terraform reads the root at all: a data source runs while it plans, and in the apply job
# that is while the job holds the approved token. The guard's static check refuses one here.
python3 "$ROOT/scripts/vault-config-guard.py" --static "$PWD"

terraform init -input=false -reconfigure -lockfile=readonly >/tmp/vc-init.log 2>&1 || { tail -15 /tmp/vc-init.log; echo "ABORT: terraform init failed."; exit 3; }
rm -f tfplan
terraform plan -input=false -no-color "${lock[@]}" -out=tfplan >/tmp/vc-plan.txt 2>&1 || { tail -30 /tmp/vc-plan.txt; echo "ABORT: terraform plan failed."; exit 3; }
terraform show -json tfplan >/tmp/vc-plan.json
grep -E '^(Plan:|No changes)' /tmp/vc-plan.txt || true

if [ "$MODE" = "watch" ]; then
  rm -f tfplan
  # set -e ends the run on a failed fetch (exit 3) or a finding (exit 1), with that exit code.
  python3 "$ROOT/scripts/vault-config-watch.py" fetch /tmp/vc-live.json
  python3 "$ROOT/scripts/vault-config-watch.py" check /tmp/vc-plan.json /tmp/vc-live.json
  exit 0
fi

# VAULT_CONFIG_GATE=protected selects the guard's second gate, for
# vault-config-protected-apply.yml (PET-1028). Any other value is the first gate.
args=()
tap="lab-write"
if [ "${VAULT_CONFIG_GATE:-}" = "protected" ]; then args=(--protected); tap="vault-admin"; fi
[ "$MODE" = "apply" ] && [ -n "${EXPECT_DIGEST:-}" ] && args+=(--expect-digest "$EXPECT_DIGEST")
python3 "$ROOT/scripts/vault-config-guard.py" /tmp/vc-plan.json "${args[@]}" --digest-out /tmp/vc-digest | tee /tmp/vc-guard.txt
digest="$(cat /tmp/vc-digest)"
changes="$(sed -n 's/^guard: examined [0-9]* resource changes: \([0-9]*\) to apply.*/\1/p' /tmp/vc-guard.txt)"
[ -n "$changes" ] || { echo "ABORT: could not read the guard's summary."; exit 1; }
echo "digest=$digest" >>"$out"; echo "changes=$changes" >>"$out"

case "$MODE" in
  plan) echo "plan: $changes change(s) this apply could make. Approve the $tap job to apply them." ;;
  apply)
    [ -n "${EXPECT_DIGEST:-}" ] || { echo "ABORT: no digest from the plan job."; exit 1; }
    [ "$changes" != "0" ] || { echo "apply: nothing to apply."; exit 0; }
    terraform apply -input=false tfplan
    rm -f tfplan
    # Verify: the same root must now plan clean.
    set +e; terraform plan -input=false -no-color -detailed-exitcode >/tmp/vc-verify.txt 2>&1; rc=$?; set -e
    [ "$rc" = "0" ] || { tail -20 /tmp/vc-verify.txt; echo "ABORT: plan after apply is not empty (exit $rc)."; exit 1; }
    echo "apply: $changes change(s) applied; plan after apply is empty." ;;
  *) echo "usage: $0 plan|apply" >&2; exit 2 ;;
esac
