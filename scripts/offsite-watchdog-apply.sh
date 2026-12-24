#!/usr/bin/env bash
# offsite-watchdog-apply.sh — plan environments/offsite-watchdog, refuse any change but a Lambda code
# update, and apply the saved plan (PET-1004). deploy-offsite-watchdog.yml runs it after Pedro's tap.
#
# The guard reads the plan as JSON. It passes only when every resource change is an in-place update
# of aws_lambda_function.fn whose only differing attributes are the code hash and the zip path
# fields. A create, delete, replace, IAM change or any other resource makes the script stop before
# the apply, with the reason. The script prints what it examined and each changed address.
# LAMBDA_ONLY=true (PET-1004) is for a stack that differs elsewhere, such as an alert address Vault
# holds differently from the live one. The full plan still runs and the guard's report on it is
# printed, then the script plans `-target=aws_lambda_function.fn` and applies that saved plan only
# when the same guard passes it. Nothing outside the target and its dependencies can change.
# The guard reads the plan, not the configuration: a provider block, a provisioner or a -var edit
# on main is for the pull request review and the tap to catch.
#
# Needs: AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY (the MinIO state key), VAULT_ADDR, VAULT_TOKEN
# (the root's Vault provider reads kv/services/aws-watchdog), TF_VAR_budget_alert_emails (the root
# declares it with no default; the workflow reads it from Vault), run from environments/offsite-watchdog.
set -euo pipefail
LAMBDA_ONLY="${LAMBDA_ONLY:-false}"
: "${AWS_ACCESS_KEY_ID:?}" "${AWS_SECRET_ACCESS_KEY:?}" "${VAULT_TOKEN:?}" "${BOUNDARY_ARN:?}" "${TF_VAR_budget_alert_emails:?}"
MODE="${1:-run}"   # run | guard-test <plan.json>
ALLOWED_ADDR='aws_lambda_function.fn'
ALLOWED_KEYS='source_code_hash last_modified source_code_size version qualified_arn qualified_invoke_arn invoke_arn'

guard() { # $1 = plan JSON file; prints a reason and exits 1 when the plan is not just a code update
  python3 - "$1" "$ALLOWED_ADDR" "$ALLOWED_KEYS" <<'PY'
import json, re, sys
plan, addr, keys = json.load(open(sys.argv[1])), sys.argv[2], set(sys.argv[3].split())
changes = plan.get("resource_changes") or []
def has_unknown(v):
    if v is True:
        return True
    if isinstance(v, dict):
        return any(has_unknown(x) for x in v.values())
    if isinstance(v, list):
        return any(has_unknown(x) for x in v)
    return False
def red(a):
    # An instance key can be a private value, such as an email address. This log is public.
    return re.sub(r"\[[^\]]*\]", "[...]", a)
examined, bad, todo = len(changes), [], 0
for key in ("action_invocations", "deferred_changes", "resource_drift"):
    if plan.get(key):
        bad.append("the plan carries %s" % key)
if plan.get("errored"):
    bad.append("the plan is marked errored")
for c in changes:
    acts = c["change"]["actions"]
    if c["change"].get("importing") or c.get("previous_address") or c.get("deposed"):
        bad.append("%s is an import, a move or a deposed object" % red(c["address"]))
        continue
    if acts == ["no-op"] or acts == ["read"]:
        continue
    todo += 1
    if c["address"] != addr or acts != ["update"]:
        bad.append("%s %s" % (red(c["address"]), "+".join(acts)))
        continue
    before, after = c["change"]["before"] or {}, c["change"]["after"] or {}
    unknown = c["change"].get("after_unknown") or {}
    for k in set(before) | set(after):
        if k in keys:
            continue
        # after_unknown mirrors the structure of the value, so a known nested value leaves an empty
        # container behind. Only a true leaf is an unknown value.
        if before.get(k) != after.get(k) or has_unknown(unknown.get(k)):
            bad.append("%s attribute %s differs or is unknown" % (red(c["address"]), k))
if plan.get("output_changes") and any(o["actions"] not in (["no-op"], ["read"]) for o in plan["output_changes"].values()):
    bad.append("an output changes")
for c in changes:
    if c["change"]["actions"] not in (["no-op"], ["read"]):
        print("  change: %s %s" % (red(c["address"]), "+".join(c["change"]["actions"])))
# Name what drifted, so a refusal can be read from this log. Attribute names only, never values.
for d in plan.get("resource_drift") or []:
    b, a = d["change"].get("before") or {}, d["change"].get("after") or {}
    keys_changed = sorted(k for k in set(b) | set(a) if b.get(k) != a.get(k))
    print("  drift: %s %s [%s]" % (red(d["address"]), "+".join(d["change"]["actions"]), ", ".join(keys_changed)))
print("guard: examined %d resource change(s), %d with a change, %d refused" % (examined, todo, len(bad)))
for b in bad:
    print("  refused: " + b)
if examined == 0:
    print("  refused: the plan read 0 resources, so it compared nothing"); sys.exit(1)
sys.exit(1 if bad else 0)
PY
}

if [ "$MODE" = guard-test ]; then guard "$2"; exit $?; fi

T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
# Terraform writes errors to stderr, and its diagnostics name resource instances, some keyed by a
# private email address. This log is public, so every call captures both streams to a file and a
# failure prints a fixed message. Only the apply output is shown, with bracketed keys redacted.
redact() { sed -E 's/\[[^]]*\]/[...]/g'; }
fail() { echo "ABORT: $1 Its output is not printed, because this log is public. Run it on 247 to read it."; exit 1; }
terraform init -input=false -no-color >"$T/init.txt" 2>&1 || fail "terraform init failed."
terraform plan -input=false -no-color -detailed-exitcode -out="$T/plan" -var "permissions_boundary_arn=$BOUNDARY_ARN" >"$T/plan.txt" 2>&1 && rc=0 || rc=$?
[ "$rc" -ne 1 ] || fail "terraform plan failed (exit 1)."
terraform show -json "$T/plan" >"$T/plan.json" 2>"$T/show.err" || fail "terraform show failed."
if [ "$rc" -eq 0 ]; then echo "offsite-watchdog: no changes, the deployed function matches main."; guard "$T/plan.json" || { echo "ABORT: the plan has no change but the guard refused it. Nothing was applied."; exit 1; }; exit 0; fi
SCOPE=()
if [ "$LAMBDA_ONLY" = true ]; then
  echo "offsite-watchdog: lambda-only. The report below covers the full plan, and none of it is applied from here."
  guard "$T/plan.json" || echo "offsite-watchdog: the full stack differs from main beyond the function. That stays unapplied."
  SCOPE=(-target="$ALLOWED_ADDR")
  echo "offsite-watchdog: planning $ALLOWED_ADDR alone."
  terraform plan -input=false -no-color -detailed-exitcode "${SCOPE[@]}" -out="$T/plan" -var "permissions_boundary_arn=$BOUNDARY_ARN" >"$T/plan.txt" 2>&1 && rc=0 || rc=$?
  [ "$rc" -ne 1 ] || fail "the targeted terraform plan failed (exit 1)."
  terraform show -json "$T/plan" >"$T/plan.json" 2>"$T/show.err" || fail "terraform show failed."
  if [ "$rc" -eq 0 ]; then echo "offsite-watchdog: the function already matches main. Nothing was applied."; guard "$T/plan.json" || exit 1; exit 0; fi
fi
guard "$T/plan.json" || { echo "ABORT: the plan is more than a Lambda code update. Nothing was applied."; exit 1; }
terraform apply -input=false -no-color "$T/plan" >"$T/apply.txt" 2>&1 && arc=0 || arc=$?
redact < "$T/apply.txt"
[ "$arc" -eq 0 ] || { echo "ABORT: terraform apply failed (exit $arc)."; exit 1; }
terraform plan -input=false -no-color -detailed-exitcode ${SCOPE[@]+"${SCOPE[@]}"} -var "permissions_boundary_arn=$BOUNDARY_ARN" >"$T/after.txt" 2>&1 && echo "offsite-watchdog: applied, and a fresh plan $([ "$LAMBDA_ONLY" = true ] && echo "of the function ")shows no changes." || { echo "ABORT: a plan after the apply still shows changes or failed."; exit 1; }
