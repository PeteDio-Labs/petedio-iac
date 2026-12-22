#!/usr/bin/env bash
# Tests for the Lab Villains route through lab-action.sh and lab-playbook.sh (PET-954). Offline: a
# fake docker records its arguments, and every refusal comes before Vault, SSH or a node.
# Run: scripts/test-lab-villain-action.sh
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
PASS=0; FAIL=0
check(){ if [ "$2" = "$3" ]; then PASS=$((PASS+1)); else FAIL=$((FAIL+1)); printf 'FAIL %s: want [%s] got [%s]\n' "$1" "$3" "$2"; fi; }
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
clean(){ env -u GITHUB_RUN_ID -u GITHUB_RUN_ATTEMPT -u GITHUB_JOB -u LAB_VILLAIN -u LAB_VILLAIN_SEED -u VILLAINS_SWITCH_SNAPSHOT -u VAULT_ADDR -u VAULT_CACERT -u VAULT_TOKEN "$@"; }

# lab-action.sh: refusals before anything is signed (exit 2), and a valid strike reaching the Vault check (exit 1).
clean scripts/lab-action.sh villain_strike joker >/dev/null 2>&1; check "a strike outside lab-action's jobs is refused" "$?" 2
clean GITHUB_JOB=build scripts/lab-action.sh villain_undo joker >/dev/null 2>&1; check "a villain in another job is refused" "$?" 2
clean GITHUB_JOB=run scripts/lab-action.sh villain_strike joker "seed=x" >/dev/null 2>&1; check "a bad seed is refused in the run job, before the tap" "$?" 2
OUT="$(clean GITHUB_JOB=run scripts/lab-action.sh villain_strike joker "seed=7" 2>&1)"; check "a valid check reaches the Vault check" "$(grep -c 'VAULT_ADDR is not set' <<<"$OUT")" 1
clean GITHUB_JOB=apply scripts/lab-action.sh villain_strike ../joker >/dev/null 2>&1; check "a path as the villain is refused" "$?" 2
clean GITHUB_JOB=apply scripts/lab-action.sh villain_strike vault >/dev/null 2>&1; check "a non-villain name is refused" "$?" 2
clean GITHUB_JOB=apply scripts/lab-action.sh villain_strike duo >/dev/null 2>&1; check "a villain not on the allowlist is refused" "$?" 2
clean GITHUB_JOB=apply scripts/lab-action.sh villain_strike joker "seed=1;id" >/dev/null 2>&1; check "a seed with more than digits is refused" "$?" 2
clean GITHUB_JOB=apply scripts/lab-action.sh villain_strike joker "group=marvel" >/dev/null 2>&1; check "any argument but seed is refused" "$?" 2
clean GITHUB_JOB=apply scripts/lab-action.sh villain_undo joker "seed=3" >/dev/null 2>&1; check "an undo with a seed is refused" "$?" 2
OUT="$(clean GITHUB_JOB=apply scripts/lab-action.sh villain_strike joker "seed=42" 2>&1)"; RC=$?
check "a valid strike passes the checks and stops at the Vault check" "$RC" 1
check "...with the Vault message" "$(grep -c 'VAULT_ADDR is not set' <<<"$OUT")" 1
OUT="$(clean GITHUB_JOB=apply scripts/lab-action.sh villain_undo thanos 2>&1)"; check "a valid undo reaches the Vault check" "$(grep -c 'VAULT_ADDR is not set' <<<"$OUT")" 1
for v in bane ultron; do
  OUT="$(clean GITHUB_JOB=apply scripts/lab-action.sh villain_strike "$v" "seed=3" 2>&1)"; check "a $v strike is allowlisted and reaches the Vault check" "$(grep -c 'VAULT_ADDR is not set' <<<"$OUT")" 1
  OUT="$(clean GITHUB_JOB=run scripts/lab-action.sh villain_undo "$v" 2>&1)"; check "a $v undo reaches the Vault check" "$(grep -c 'VAULT_ADDR is not set' <<<"$OUT")" 1
done
clean GITHUB_JOB=apply scripts/lab-action.sh villain_strike reverse-flash >/dev/null 2>&1; check "reverse-flash is still off the allowlist" "$?" 2

# guest_bounce (the Bazarr 222 test): the same job rule, a VMID pattern, no arguments, and the summary
# regex lab-action.sh uses, matched against every line the script can end with.
clean scripts/lab-action.sh guest_bounce 222 >/dev/null 2>&1; check "a bounce outside lab-action's jobs is refused" "$?" 2
clean GITHUB_JOB=build scripts/lab-action.sh guest_bounce 222 >/dev/null 2>&1; check "a bounce in another job is refused" "$?" 2
clean GITHUB_JOB=apply scripts/lab-action.sh guest_bounce "222;id" >/dev/null 2>&1; check "a bounce target that is not a VMID is refused" "$?" 2
clean GITHUB_JOB=apply scripts/lab-action.sh guest_bounce 22 >/dev/null 2>&1; check "a two-digit bounce target is refused" "$?" 2
clean GITHUB_JOB=apply scripts/lab-action.sh guest_bounce 222 "x=1" >/dev/null 2>&1; check "a bounce with arguments is refused" "$?" 2
OUT="$(clean GITHUB_JOB=apply scripts/lab-action.sh guest_bounce 222 2>&1)"; check "a valid bounce reaches the Vault check" "$(grep -c 'VAULT_ADDR is not set' <<<"$OUT")" 1
RE="$(sed -n 's/^ *SUMMARY="\^bounce \$BOUNCE_MODE \(.*\)" ;;$/\1/p' scripts/lab-action.sh)"
check "the bounce summary regex is found" "$([ -n "$RE" ] && echo y)" y
for line in "bounce check 222 bazarr: preflight ok; nothing changed" \
            "bounce apply 222 bazarr: down 2026-12-19T10:31:00Z, started 2026-12-19T10:32:20Z, Kuma saw it down: yes, up again" \
            "bounce apply 222: refused, nothing changed" \
            "bounce apply 222: failed; guest running: unknown; dead-man armed: yes" \
            "bounce check 222: failed in the preflight, nothing changed"; do
  mode="$(cut -d' ' -f2 <<<"$line")"
  check "the summary regex matches: $line" "$(grep -cE "^bounce $mode $RE" <<<"$line")" 1
done
# guest_restart (PET-1069): the same job rule, a VMID pattern and no arguments.
clean scripts/lab-action.sh guest_restart 222 >/dev/null 2>&1; check "a restart outside lab-action's jobs is refused" "$?" 2
clean GITHUB_JOB=build scripts/lab-action.sh guest_restart 222 >/dev/null 2>&1; check "a restart in another job is refused" "$?" 2
clean GITHUB_JOB=apply scripts/lab-action.sh guest_restart "222;id" >/dev/null 2>&1; check "a restart target that is not a VMID is refused" "$?" 2
clean GITHUB_JOB=apply scripts/lab-action.sh guest_restart 222 "x=1" >/dev/null 2>&1; check "a restart with arguments is refused" "$?" 2
OUT="$(clean GITHUB_JOB=apply scripts/lab-action.sh guest_restart 222 2>&1)"; check "a valid restart reaches the Vault check" "$(grep -c 'VAULT_ADDR is not set' <<<"$OUT")" 1

# lab-playbook.sh: a fake docker prints what Ansible would receive.
mkdir -p "$T/bin" "$T/home/.ssh"
# shellcheck disable=SC2016 # the fake docker's own script
printf '#!/bin/sh\n[ "$1" = build ] && exit 0\nprintf "%%s\\n" "$@"\nexit 0\n' > "$T/bin/docker"; chmod +x "$T/bin/docker"
for f in config lab_runner lab_runner-cert.pub; do : > "$T/home/.ssh/$f"; done; : > "$T/kh"
# run_pb <mode> <playbook> [VAR=value ...]
run_pb(){ local mode="$1" name="$2"; shift 2
  clean HOME="$T/home" LAB_KNOWN_HOSTS="$T/kh" PATH="$T/bin:$PATH" "$@" scripts/lab-playbook.sh "$mode" "$name" 2>&1; }

run_pb apply villain/joker.yml >/dev/null; check "a plain apply of a villain playbook is refused" "$?" 2
run_pb apply base/patch-guests.yml LAB_VILLAIN=strike >/dev/null; check "villain variables on another playbook are refused" "$?" 2
run_pb apply villain/joker.yml LAB_VILLAIN=nuke >/dev/null; check "an unknown villain mode is refused" "$?" 2
run_pb apply villain/joker.yml LAB_VILLAIN=strike LAB_VILLAIN_SEED=1x >/dev/null; check "a bad seed is refused" "$?" 2
run_pb apply villain/joker.yml LAB_VILLAIN=undo LAB_VILLAIN_SEED=1 >/dev/null; check "an undo seed is refused" "$?" 2
run_pb apply villain/joker.yml LAB_VILLAIN=strike LAB_PATCH_ONLY=1 LAB_PATCH_KNOWN=1 >/dev/null; check "window and villain variables together are refused" "$?" 2

OUT="$(run_pb apply villain/joker.yml LAB_VILLAIN=strike LAB_VILLAIN_SEED=42 VILLAINS_SWITCH_SNAPSHOT=true)"
check "a strike passes villain_enabled and the seed" "$(grep -cxF '{"villain_enabled":true,"villain_seed":"42"}' <<<"$OUT")" 1
check "a strike passes the switch snapshot" "$(grep -cxF 'VILLAINS_SWITCH_SNAPSHOT=true' <<<"$OUT")" 1
OUT="$(run_pb apply villain/thanos.yml LAB_VILLAIN=strike)"
check "a strike with no seed passes villain_enabled only" "$(grep -cxF '{"villain_enabled":true}' <<<"$OUT")" 1
check "a missing switch reaches the play as empty, which is off" "$(grep -cxF 'VILLAINS_SWITCH_SNAPSHOT=' <<<"$OUT")" 1
OUT="$(run_pb apply villain/joker.yml LAB_VILLAIN=undo)"
check "an undo passes villain_undo" "$(grep -cxF '{"villain_undo":true}' <<<"$OUT")" 1
check "an undo never passes villain_enabled" "$(grep -c 'villain_enabled' <<<"$OUT")" 0
OUT="$(run_pb check villain/joker.yml)"
check "a bare check passes no villain variable" "$(grep -c 'villain_enabled\|villain_undo' <<<"$OUT")" 0
OUT="$(run_pb check villain/joker.yml LAB_VILLAIN=strike LAB_VILLAIN_SEED=42 GITHUB_RUN_ID=9)"
check "a strike check passes the seed only" "$(grep -cxF '{"villain_seed":"42"}' <<<"$OUT")" 1
check "a strike check never passes villain_enabled" "$(grep -c 'villain_enabled' <<<"$OUT")" 0
check "a check runs no named container" "$(grep -c '^lab-villain-' <<<"$OUT")" 0
OUT="$(run_pb check villain/joker.yml LAB_VILLAIN=strike)"
check "a strike check with no seed passes no extra variables" "$(grep -c 'villain_' <<<"$OUT")" 0
OUT="$(run_pb check villain/thanos.yml LAB_VILLAIN=undo)"
check "an undo check checks the undo path" "$(grep -cxF '{"villain_undo":true}' <<<"$OUT")" 1
OUT="$(run_pb apply villain/joker.yml LAB_VILLAIN=strike GITHUB_RUN_ID=123 GITHUB_RUN_ATTEMPT=2)"
check "a strike apply runs a container the cancel step can name" "$(grep -cxF 'lab-villain-123-2-strike' <<<"$OUT")" 1
check "a villain play gets the snapshot marker" "$(grep -cxF 'LAB_ACTION_VILLAIN=1' <<<"$OUT")" 1
OUT="$(run_pb check proxmox/configure-decoys.yml VILLAINS_SWITCH_SNAPSHOT=true)"
check "a non-villain playbook never gets the switch" "$(grep -c 'VILLAINS_SWITCH_SNAPSHOT\|LAB_ACTION_VILLAIN' <<<"$OUT")" 0

# base/patch-guests.yml by batch (PET-1184): an apply names a batch, a check may take none, and a bad value is refused before Vault.
clean scripts/lab-action.sh playbook_apply base/patch-guests.yml >/dev/null 2>&1; check "an apply of patch-guests with no batch is refused" "$?" 2
clean scripts/lab-action.sh playbook_apply base/patch-guests.yml "batch=vault" >/dev/null 2>&1; check "an unknown batch is refused" "$?" 2
clean scripts/lab-action.sh playbook_apply base/patch-guests.yml "batch=apps;id" >/dev/null 2>&1; check "a batch with more than the name is refused" "$?" 2
clean scripts/lab-action.sh playbook_check base/patch-guests.yml "x=1" >/dev/null 2>&1; check "a check with a bad argument is refused" "$?" 2
clean scripts/lab-action.sh playbook_apply base/configure-timezone.yml "batch=apps" >/dev/null 2>&1; check "another playbook takes no argument" "$?" 2
for b in apps platform plex rest; do
  OUT="$(clean scripts/lab-action.sh playbook_apply base/patch-guests.yml "batch=$b" 2>&1)"; check "an apply of batch $b passes the checks and reaches the Vault check" "$(grep -c 'VAULT_ADDR is not set' <<<"$OUT")" 1
done
OUT="$(clean scripts/lab-action.sh playbook_check base/patch-guests.yml 2>&1)"; check "a check of every guest still runs" "$(grep -c 'VAULT_ADDR is not set' <<<"$OUT")" 1

echo "test-lab-villain-action: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
