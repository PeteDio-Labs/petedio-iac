#!/usr/bin/env bash
# lab-action — run one allowlisted lab action from the homelab runner (PET-861).
#
#   scripts/lab-action.sh lab_verify    # scripts/lab-verify.sh --quiet
#   scripts/lab-action.sh lab_updates   # scripts/lab-updates.sh
#   scripts/lab-action.sh playbook_check <playbook.yml>   # scripts/lab-playbook.sh check
#   scripts/lab-action.sh playbook_apply <playbook.yml>   # only in the lab-write job
#   scripts/lab-action.sh lab_probe <journal|mtrace|media_ask|guests|health|backup_jobs|vzdump_log|node_tasks|ollama_ps|prometheus|guest_unit|schedule|gateway|vault_audit|loki_hosts|loki_top|hippocampus|warehouse|warehouse_errors> "<key=value ...>"   # read-only, on 237
#   scripts/lab-action.sh villain_strike <joker|thanos|bane|ultron> ["seed=N"]   # check in the run job, strike in the lab-write job
#   scripts/lab-action.sh guest_bounce 222                          # check in the run job, bounce in the lab-write job
#   scripts/lab-action.sh villain_undo <joker|thanos|bane|ultron>                # check in the run job, undo in the lab-write job
#   scripts/lab-action.sh repo_vars     # prints the allowlisted repo variables from $REPO_VARS_JSON; reaches no node
#
# .github/workflows/lab-action.yml calls this on a homelab runner when a thread dispatches it, so
# a read-back no longer needs a paste-in prompt on 247 or the Mac. Both actions are checks, so
# they run with no approval. A write action belongs to a later phase and waits on the `lab-write`
# environment, which only Pedro can approve.
#
# HOW IT REACHES THE NODES. It makes a fresh ed25519 key in a temporary HOME and asks Vault to
# sign it as lab-runner (vault-config/ssh.tf). The nodes map that principal to root
# (roles/ssh-ca, group_vars for the node groups). The certificate works only from runners 232
# and 233, because both carry the homelab label and either can take the job, and only for 30
# minutes. The key and certificate are deleted on exit. No standing key exists anywhere.
#
# WHAT IT PRINTS. The run log is public, because petedio-iac is. The scripts print status and
# counts, never values. This wrapper also masks any run of 32 or more letters, digits, `_` or
# `-`, which covers API keys and tokens and, as a cost, commit SHAs. It exits non-zero when the
# action fails, when Vault refuses, and when the script ends without its summary line, so a run
# that examined nothing never reads as green.
#
# SIDE EFFECTS. lab-verify.sh is not purely a read: to prove storage works, it creates and then
# deletes one temporary file each in /etc/pve, /mnt/downloads, the guests' media mounts and an
# arr release directory. Those probes stay. Under LAB_ACTION=1 it skips its one probe that pulls
# and runs a container image (hello-world on the runners).
#
# Needs: VAULT_ADDR, VAULT_CACERT and VAULT_TOKEN (the lab-action-read role), curl, python3,
# ssh-keygen, ssh, and the pinned node keys in /etc/ssh/lab-node-known-hosts.
set -euo pipefail

ACTION="${1:-}"
TARGET="${2:-}"
PROBE_ARGS="${3:-}"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# Only the villain branch below sets these; an inherited value never reaches lab-playbook.sh.
unset LAB_VILLAIN LAB_VILLAIN_SEED

# repo_vars (PET-884) reads the repository variables the workflow passes in. It reaches no node and
# signs nothing, so it runs before the Vault and SSH setup. The allowlist is a file of names, and
# a name that is not in it is never printed. Variables are not secrets, but the log is public.
if [ "$ACTION" = repo_vars ]; then
  exec python3 "$REPO_ROOT/scripts/lab-repo-vars.py" "$REPO_ROOT/scripts/lab-repo-vars.txt"
fi

# The allowlist. An action not named here is refused before anything is signed.
case "$ACTION" in
  lab_verify)  CMD=("$REPO_ROOT/scripts/lab-verify.sh" --quiet); SUMMARY='^[0-9]+ passed, [0-9]+ failed, [0-9]+ skipped' ;;
  lab_updates) CMD=("$REPO_ROOT/scripts/lab-updates.sh");        SUMMARY='^examined [0-9]+ hosts or guests' ;;
  # Phase 2: a playbook on the nodes. lab-playbook.sh runs the guard before Ansible starts. The
  # workflow runs playbook_apply only in the lab-write job, after a clean check at the same commit.
  playbook_check|playbook_apply)
    # The name must match a fixed pattern and appear in the allowlist before anything is signed.
    # This needs no PyYAML, so it holds on a runner without it.
    if ! [[ "$TARGET" =~ ^([a-z0-9][a-z0-9-]*/)?[a-z0-9][a-z0-9-]*\.yml$ ]] \
       || ! sed -e 's/#.*//' -e 's/[[:space:]]//g' "$REPO_ROOT/scripts/lab-playbooks.txt" | grep -qxF "$TARGET"; then
      echo "REFUSED: '$TARGET' is not a playbook name in scripts/lab-playbooks.txt." >&2
      exit 2
    fi
    if python3 -c 'import yaml' 2>/dev/null; then
      python3 "$REPO_ROOT/scripts/lab-playbook-guard.py" "$TARGET" || exit 2
    fi
    # base/patch-guests.yml takes batch=apps|platform|plex (scripts/lab-window-batches.txt), the same batches the
    # weekly window patches. A whole-fleet apply ran past the 28-minute job and was cancelled mid-pass (2026-12-22),
    # so an apply of this playbook needs a batch. A check may still run on every guest. Any other playbook takes no argument.
    if [ "$TARGET" = base/patch-guests.yml ]; then
      if [ -n "$PROBE_ARGS" ]; then
        [[ "$PROBE_ARGS" =~ ^batch=(apps|platform|plex|rest)$ ]] \
          || { echo "REFUSED: base/patch-guests.yml takes batch=apps, platform, plex or rest." >&2; exit 2; }
        WINDOW_VARS="$(python3 "$REPO_ROOT/scripts/lab-window.py" vmids "${BASH_REMATCH[1]}")" || exit 2
        LAB_PATCH_ONLY="$(sed -n 's/^ONLY=//p' <<<"$WINDOW_VARS")"
        LAB_PATCH_KNOWN="$(sed -n 's/^KNOWN=//p' <<<"$WINDOW_VARS")"
        [ -n "$LAB_PATCH_ONLY" ] && [ -n "$LAB_PATCH_KNOWN" ] || { echo "REFUSED: batch '${BASH_REMATCH[1]}' resolved to no guests." >&2; exit 2; }
        export LAB_PATCH_ONLY LAB_PATCH_KNOWN
      elif [ "$ACTION" = playbook_apply ]; then
        echo "REFUSED: an apply of base/patch-guests.yml needs batch=apps, platform, plex or rest; every guest at once does not fit the 28-minute job." >&2
        exit 2
      fi
    elif [ -n "$PROBE_ARGS" ]; then
      echo "REFUSED: $TARGET takes no argument." >&2
      exit 2
    fi
    # A check-only playbook needs a secret that no lab-action job holds, so its apply always fails.
    # LAB_REQUESTED is the action Pedro was asked for: the run job passes ACTION=playbook_check for an
    # apply, and refusing there means no tap is ever requested.
    if { [ "$ACTION" = playbook_apply ] || [ "${LAB_REQUESTED:-}" = playbook_apply ]; } \
       && sed -e 's/#.*//' -e 's/[[:space:]]//g' "$REPO_ROOT/scripts/lab-check-only.txt" | grep -qxF "$TARGET"; then
      echo "REFUSED: '$TARGET' is check only (scripts/lab-check-only.txt); its deploy workflow applies it." >&2
      exit 2
    fi
    CMD=("$REPO_ROOT/scripts/lab-playbook.sh" "${ACTION#playbook_}" "$TARGET")
    SUMMARY='^playbook (check|apply) ([a-z0-9-]+/)?[a-z0-9-]+\.yml: [0-9]+ of [0-9]+ hosts' ;;
  # The unattended weekly patch (PET window). Only .github/workflows/lab-window.yml may run it, with
  # the `schedule` or `workflow_dispatch` event: each has its own Vault role, and both bind this file. It runs ONE playbook, with VMIDs read from
  # scripts/lab-window-batches.txt, and takes the batch name from the argument, never the VMIDs.
  playbook_window)
    { [ "${GITHUB_EVENT_NAME:-}" = schedule ] || [ "${GITHUB_EVENT_NAME:-}" = workflow_dispatch ]; } \
      && [[ "${GITHUB_WORKFLOW_REF:-}" == */.github/workflows/lab-window.yml@refs/heads/main ]] \
      || { echo "REFUSED: playbook_window runs only from lab-window.yml, on its schedule or a dispatch." >&2; exit 2; }
    BATCH="$TARGET"
    WINDOW_VARS="$(python3 "$REPO_ROOT/scripts/lab-window.py" vmids "$BATCH")" || exit 2
    LAB_PATCH_ONLY="$(sed -n 's/^ONLY=//p' <<<"$WINDOW_VARS")"
    LAB_PATCH_KNOWN="$(sed -n 's/^KNOWN=//p' <<<"$WINDOW_VARS")"
    [ -n "$LAB_PATCH_ONLY" ] && [ -n "$LAB_PATCH_KNOWN" ] || { echo "REFUSED: batch '$BATCH' resolved to no guests." >&2; exit 2; }
    export LAB_PATCH_ONLY LAB_PATCH_KNOWN
    # The window runs over the lab-patch account (PET-1260): three fixed verbs, never root.
    CMD=("$REPO_ROOT/scripts/lab-patch-window.sh" "$BATCH")
    SUMMARY='^patch window [a-z0-9-]+: [0-9]+ of [0-9]+ nodes' ;;
  # A Lab Villains strike or undo (PET-954), against the decoys on vmbr66 only. lab-action.yml runs
  # the same action twice: in the `run` job it checks (check mode strikes nothing), and in the `apply`
  # job, after Pedro approves the lab-write environment, it applies. The job name decides which, and
  # any other job is refused. The target is a villain's name, never a path, and the only extra input
  # is a replay seed of digits, validated here in both jobs, so a bad seed fails before the tap.
  # lab-playbook.sh turns LAB_VILLAIN into the play's own variables and refuses a villain playbook in
  # any other apply. The play still runs guard.py preflight: the kill switch, quiet hours and Kuma.
  villain_strike|villain_undo)
    case "${GITHUB_JOB:-}" in
      run) VILLAIN_MODE=check ;;
      apply) VILLAIN_MODE=apply ;;
      *) echo "REFUSED: $ACTION runs only in lab-action.yml's run or apply job." >&2; exit 2 ;;
    esac
    [[ "$TARGET" =~ ^(joker|thanos|reverse-flash|clock-king|duo|bane|ultron)$ ]] \
      || { echo "REFUSED: '$TARGET' is not a villain (joker, thanos, reverse-flash, clock-king, duo, bane, ultron)." >&2; exit 2; }
    LAB_VILLAIN="${ACTION#villain_}"
    LAB_VILLAIN_SEED=
    if [ -n "$PROBE_ARGS" ]; then
      [ "$LAB_VILLAIN" = strike ] && [[ "$PROBE_ARGS" =~ ^seed=([0-9]{1,10})$ ]] \
        || { echo "REFUSED: the only argument a villain takes is seed=<digits>, and only on a strike." >&2; exit 2; }
      LAB_VILLAIN_SEED="${BASH_REMATCH[1]}"
    fi
    export LAB_VILLAIN LAB_VILLAIN_SEED
    TARGET="villain/$TARGET.yml"
    sed -e 's/#.*//' -e 's/[[:space:]]//g' "$REPO_ROOT/scripts/lab-playbooks.txt" | grep -qxF "$TARGET" \
      || { echo "REFUSED: '$TARGET' is not in scripts/lab-playbooks.txt." >&2; exit 2; }
    if python3 -c 'import yaml' 2>/dev/null; then
      python3 "$REPO_ROOT/scripts/lab-playbook-guard.py" "$TARGET" || exit 2
    fi
    CMD=("$REPO_ROOT/scripts/lab-playbook.sh" "$VILLAIN_MODE" "$TARGET")
    SUMMARY="^playbook $VILLAIN_MODE villain/[a-z-]+\\.yml: [0-9]+ of [0-9]+ hosts" ;;
  # The gentle real-service test (PET-954): stop one guest from scripts/lab-guest-bounce.py's
  # one-row table for about a minute, start it, and score Kuma. Like the villains, the run job checks
  # and the apply job, behind Pedro's lab-write tap, bounces. Any other job is refused.
  guest_bounce)
    case "${GITHUB_JOB:-}" in
      run) BOUNCE_MODE=check ;;
      apply) BOUNCE_MODE=apply ;;
      *) echo "REFUSED: guest_bounce runs only in lab-action.yml's run or apply job." >&2; exit 2 ;;
    esac
    [[ "$TARGET" =~ ^[0-9]{3}$ ]] || { echo "REFUSED: '$TARGET' is not a VMID." >&2; exit 2; }
    [ -z "$PROBE_ARGS" ] || { echo "REFUSED: guest_bounce takes no arguments." >&2; exit 2; }
    CMD=(python3 "$REPO_ROOT/scripts/lab-guest-bounce.py" "$BOUNCE_MODE" "$TARGET")
    SUMMARY="^bounce $BOUNCE_MODE [0-9]+[ :]" ;;
  # The repair twin (PET-1069): restart one guest from scripts/lab-guest-restart.py's one-row table, and only
  # while its Kuma monitor has been DOWN for several beats. The same two jobs as the bounce: the run job checks,
  # and the apply job, behind Pedro's lab-write tap, restarts. Any other job is refused.
  guest_restart)
    case "${GITHUB_JOB:-}" in
      run) RESTART_MODE=check ;;
      apply) RESTART_MODE=apply ;;
      *) echo "REFUSED: guest_restart runs only in lab-action.yml's run or apply job." >&2; exit 2 ;;
    esac
    [[ "$TARGET" =~ ^[0-9]{3}$ ]] || { echo "REFUSED: '$TARGET' is not a VMID." >&2; exit 2; }
    [ -z "$PROBE_ARGS" ] || { echo "REFUSED: guest_restart takes no arguments." >&2; exit 2; }
    CMD=(python3 "$REPO_ROOT/scripts/lab-guest-restart.py" "$RESTART_MODE" "$TARGET")
    SUMMARY="^restart $RESTART_MODE [0-9]+[ :]" ;;
  # A read-only probe inside LXC 237 (PET-878, PET-879). scripts/lab-probe.sh validates each value against a
  # strict pattern and reads lab-agent's own token inside 237; nothing is placed.
  lab_probe)
    [[ "$TARGET" =~ ^(journal|mtrace|media_ask|guests|health|backup_jobs|vzdump_log|node_tasks|ollama_ps|prometheus|guest_unit|schedule|gateway|vault_audit|loki_hosts|loki_top|hippocampus|warehouse|warehouse_errors)$ ]] || { echo "REFUSED: '$TARGET' is not a probe (journal, mtrace, media_ask, guests, health, backup_jobs, vzdump_log, node_tasks, ollama_ps, prometheus, guest_unit, schedule, gateway, vault_audit, loki_hosts, loki_top, hippocampus, warehouse, warehouse_errors)." >&2; exit 2; }
    CMD=("$REPO_ROOT/scripts/lab-probe.sh" "$TARGET" "$PROBE_ARGS")
    SUMMARY='^probe (journal|mtrace|media_ask|guests|health|backup_jobs|vzdump_log|node_tasks|ollama_ps|prometheus|guest_unit|schedule|gateway|vault_audit|loki_hosts|loki_top|hippocampus|warehouse|warehouse_errors):' ;;
  *) echo "REFUSED: '$ACTION' is not an allowlisted action (lab_verify, lab_updates, lab_probe, repo_vars, playbook_check, playbook_apply, villain_strike, villain_undo, guest_bounce, guest_restart)." >&2; exit 2 ;;
esac

# Which principal this run signs (PET-1258, PET-1260). The patch window signs lab-patch. A probe that reads the nodes only through roles/lab-read's
# fixed verbs signs lab-read: the nodes run nothing else for it, as a non-root account. Every other
# action still signs lab-runner, which is root, until it has a verb.
PRINCIPAL=lab-runner
NODE_USER=root
if [ "$ACTION" = lab_probe ] && [[ " guests backup_jobs vzdump_log node_tasks " == *" $TARGET "* ]]; then
  PRINCIPAL=lab-read
  NODE_USER=lab-read
fi
if [ "$ACTION" = playbook_window ]; then
  PRINCIPAL=lab-patch
  NODE_USER=lab-patch
fi

for v in VAULT_ADDR VAULT_CACERT VAULT_TOKEN; do
  [ -n "${!v:-}" ] || { echo "ABORT: $v is not set; the job did not log in to Vault." >&2; exit 1; }
done

# The nodes' host keys, pinned by ansible/playbooks/access/configure-lab-runner-known-hosts.yml. Check
# before anything is signed, so a runner without them mints no certificate.
KNOWN_HOSTS="${LAB_KNOWN_HOSTS:-/etc/ssh/lab-node-known-hosts}"
for h in 192.168.50.10 192.168.50.11 192.168.50.12; do
  grep -qE "(^|,)$h ssh-ed25519 " "$KNOWN_HOSTS" 2>/dev/null || {
    echo "ABORT: no pinned host key for $h in $KNOWN_HOSTS; run access/configure-lab-runner-known-hosts.yml." >&2
    exit 1
  }
done

umask 077
# Under RUNNER_TEMP in a job, which the runner empties when the job ends, so the key and certificate
# go even when a cancel kills this process before its trap runs.
WORK="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/lab-action.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
export HOME="$WORK/home"
mkdir -p "$HOME/.ssh"

# Sign a fresh key. A sealed Vault refuses here, and the run fails with Vault's own words.
ssh-keygen -q -t ed25519 -N '' -C "lab-action-$ACTION" -f "$HOME/.ssh/lab_runner"
python3 -c 'import json,sys; print(json.dumps({"public_key": open(sys.argv[1]).read().strip()}))' \
  "$HOME/.ssh/lab_runner.pub" > "$WORK/sign.json"
# The token goes in a 0600 header file, never on curl's command line, where another local user
# could read it from the process list.
printf 'X-Vault-Token: %s\n' "$VAULT_TOKEN" > "$WORK/vault.hdr"
if ! curl -sS --fail-with-body --cacert "$VAULT_CACERT" -m 15 \
    -H @"$WORK/vault.hdr" -X POST --data @"$WORK/sign.json" \
    "$VAULT_ADDR/v1/ssh-client-signer/sign/$PRINCIPAL" > "$WORK/signed.json"; then  # lint-ok: a POST to the lab's own Vault for a signed cert, not an artifact download
  echo "ABORT: Vault refused to sign the $PRINCIPAL key: $(head -c 300 "$WORK/signed.json")" >&2
  exit 1
fi
python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["data"]["signed_key"].strip())' \
  "$WORK/signed.json" > "$HOME/.ssh/lab_runner-cert.pub"
grep -qx " *$PRINCIPAL" <<<"$(ssh-keygen -L -f "$HOME/.ssh/lab_runner-cert.pub")" \
  || { echo "ABORT: the signed certificate does not name the $PRINCIPAL principal." >&2; exit 1; }
echo "lab-action: signed $PRINCIPAL; the nodes see user $NODE_USER"
# lab_verify compares the policy and role names Vault holds with the names vault-config declares
# (PET-894). Read them now, while the token lives. A refused or failed listing is written as null,
# which the check reports as unread, never as an empty list.
vault_names() {  # path -> a JSON array of names, or null
  curl -sS --fail --cacert "$VAULT_CACERT" -m 10 -H @"$WORK/vault.hdr" "$VAULT_ADDR/v1/$1?list=true" 2>/dev/null \
    | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin)["data"]["keys"]))' 2>/dev/null || echo null
}
if [ "$ACTION" = lab_verify ]; then
  printf '{"policies":%s,"jwt_roles":%s,"approle_roles":%s}\n' \
    "$(vault_names sys/policies/acl)" "$(vault_names auth/jwt-github/role)" "$(vault_names auth/approle/role)" \
    > "$WORK/vault-live.json"
  export LAB_VAULT_LIVE="$WORK/vault-live.json"
fi
# The scripts need no Vault access. Revoke the token now, so it dies with the signing and not at
# the end of its TTL, and never hand it to them.
curl -sS --fail --cacert "$VAULT_CACERT" -m 10 -o /dev/null -H @"$WORK/vault.hdr" \
  -X POST "$VAULT_ADDR/v1/auth/token/revoke-self" \
  || echo "WARN: could not revoke the Vault token; it expires at the end of its 15-minute TTL." >&2
unset VAULT_TOKEN
rm -f "$WORK/vault.hdr"
# lab-verify.sh skips, rather than fails, the checks this runner has no key for, and skips the
# probe that pulls and runs an image.
export LAB_ACTION=1

# The aliases lab-verify.sh and lab-updates.sh use, mapped to the nodes' addresses as root. pve01
# is reached by address in lab-verify.sh, so it gets a Host block by address. pi1 and the runners
# accept no lab-runner certificate, so lab-verify.sh skips their checks under LAB_ACTION=1.
#
# Host keys: only the pinned file counts, with StrictHostKeyChecking=yes, so a machine that answers
# in a node's place is refused before any output reaches the scripts. lab-verify.sh passes some
# node output to `eval`, so trusting a first contact would let an impostor run commands here.
cat > "$HOME/.ssh/config" <<EOF
Host pve02
  HostName 192.168.50.11
Host pve03
  HostName 192.168.50.10
Host pve02 pve03 192.168.50.10 192.168.50.11 192.168.50.12
  User $NODE_USER
  IdentityFile $HOME/.ssh/lab_runner
  CertificateFile $HOME/.ssh/lab_runner-cert.pub
  IdentitiesOnly yes
Host *
  StrictHostKeyChecking yes
  UserKnownHostsFile $KNOWN_HOSTS
  GlobalKnownHostsFile $KNOWN_HOSTS
EOF

# ssh reads ~/.ssh/config from the account's passwd home, not from $HOME, so the scripts' plain
# `ssh` calls would never see this config. A wrapper first on PATH passes it with -F.
mkdir -p "$WORK/bin"
REAL_SSH="$(command -v ssh)"
printf '#!/bin/sh\nexec %s -F %s "$@"\n' "$REAL_SSH" "$HOME/.ssh/config" > "$WORK/bin/ssh"
chmod 700 "$WORK/bin/ssh"
export PATH="$WORK/bin:$PATH"

echo "lab-action: $ACTION at $(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown-sha)"
set +e
"${CMD[@]}" > "$WORK/out.txt" 2>&1
RC=$?
set -e

# Mask before anything leaves the job, then strip colour codes for a readable log.
sed -E -e 's/\x1b\[[0-9;]*m//g' -e 's/\b[A-Za-z0-9_-]{32,}\b/[masked]/g' "$WORK/out.txt" > "$WORK/clean.txt"
cat "$WORK/clean.txt"

LINE="$(grep -E "$SUMMARY" "$WORK/clean.txt" | tail -1 || true)"
if [ -z "$LINE" ]; then
  echo "FAILED: $ACTION ended (exit $RC) without its summary line, so it examined nothing provable." >&2
  exit 1
fi
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  # shellcheck disable=SC2016 # the backticks are Markdown, not a command
  printf '### %s\n\n`%s` exit %d\n' "$ACTION" "$LINE" "$RC" >> "$GITHUB_STEP_SUMMARY"
fi
echo "lab-action: $ACTION exit $RC: $LINE"
exit "$RC"
