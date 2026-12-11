#!/usr/bin/env bash
# authentik-return-to-lab.sh — the planned move of Authentik from AWS back to LXC 119, with no
# data lost. It is the cutover in reverse. Run it from the Mac, which reaches the AWS account and
# pve03, before the AWS credits end or whenever the lab should serve again.
#
# This is not the emergency rollback. When AWS is down there is nothing to copy: start 119 on
# last night's restore with `scripts/seed-authentik-aws.sh --start-lab` and move the name.
# docs/runbooks/authentik-aws.md has both paths.
#
# WHAT IT DOES, IN ORDER.
#   1. Checks that AWS is the serving copy (accept_restore = false) and that 119 is its armed
#      standby: server and worker stopped, no restore half done. It never arms 119 itself, so
#      it cannot turn a lab database that serves, or that nobody proved, into a restore target.
#   2. Holds the AWS host (state/HOLD) and stops its server and worker. Sign-in pauses here.
#   3. Runs the AWS host's backup, which writes backups/LATEST with the dump's digest and row counts.
#   4. Runs the standby restore on 119 and checks that 119 restored that exact dump.
#   5. Reads the row counts on 119 and compares them with the counts in LATEST.
#   6. Starts 119's server and worker, disarms the standby once both run, and prints the merge
#      that moves auth.pdlab.dev.
# When any step fails, it stops 119 if it started it, leaves 119 the armed standby, releases the
# hold, so the AWS host serves again within two minutes, and exits non-zero. 119 is started only
# after the counts match.
#
# --release-aws removes the hold and nothing else. While accept_restore is false it does so only
# when 119 is stopped and armed, so the AWS copy never serves beside a second live copy or
# without a standby. While accept_restore is true the AWS copy is a rehearsal copy, and the
# release is how a second cutover begins (docs/runbooks/authentik-aws.md).
#
# It places no credential. It runs commands on the AWS host through SSM Run Command.
#
#   AWS:   a profile for account 847547470418 that can use SSM Run Command and read the bucket.
#   pve03: ssh as root (default root@192.168.50.10), which runs `pct exec 119`. The key is
#          $PVE_SSH_KEY (default ~/.ssh/id_ed25519_proxmox_pedro).
#
# Usage:
#   ./scripts/authentik-return-to-lab.sh --profile <profile>
#   ./scripts/authentik-return-to-lab.sh --profile <profile> --release-aws   # undo the hold only
set -euo pipefail
umask 077

PROFILE=""; RELEASE=0; PVE="${PVE_HOST:-root@192.168.50.10}"; VMID=119
while [ $# -gt 0 ]; do
  case "$1" in
    --profile) PROFILE="${2:?--profile needs a name}"; shift 2 ;;
    --release-aws) RELEASE=1; shift ;;
    --pve-host) PVE="${2:?--pve-host needs user@host}"; shift 2 ;;
    -h|--help) sed -n '2,36p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done
[ -n "$PROFILE" ] || { echo "ABORT: pass --profile <aws profile>." >&2; exit 2; }
ACCT="847547470418"; REGION="us-east-2"; BUCKET="petedio-authentik-$ACCT"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }
for t in aws jq ssh; do command -v "$t" >/dev/null || die "$t not in PATH."; done
aws_(){ aws --profile "$PROFILE" --region "$REGION" --no-cli-pager "$@"; }
# root@pve03 accepts the Proxmox key, which is not an ssh default identity. When the key file is
# absent, ssh falls back to its own identities and agent.
PVE_SSH_KEY="${PVE_SSH_KEY:-$HOME/.ssh/id_ed25519_proxmox_pedro}"
pve_ssh(){ if [ -f "$PVE_SSH_KEY" ]; then ssh -o BatchMode=yes -o IdentitiesOnly=yes -i "$PVE_SSH_KEY" "$@"; else ssh -o BatchMode=yes "$@"; fi; }
lab(){ pve_ssh "$PVE" "pct exec $VMID -- $1"; }
# Prints which of server and worker run. A failed read returns 1, so it never reads as "none".
lab_running(){ local o; o="$(lab "sh -c 'cd /opt/authentik && docker compose ps --status running --services'")" || return 1; printf '%s\n' "$o" | grep -E '^(server|worker)$' | tr '\n' ' ' || true; }
locked(){ lab "flock -w 900 /run/authentik-standby.lock sh -c '$1'"; }
# Ask the standby for one run, so its state file and metrics follow this script at once.
refresh(){ lab "systemctl start --no-block authentik-standby.service" >/dev/null 2>&1 || true; }
TMP="$(mktemp -d)"
IID=""

# Run one shell command on the AWS host and wait for it. Output lands in $TMP/ssm.out.
ssm_run(){ # $1 label, $2 command
  local cid st i
  jq -n --arg c "$2" '{commands: ["set -eu", $c]}' > "$TMP/ssm-params.json"
  cid="$(aws_ ssm send-command --instance-ids "$IID" --document-name AWS-RunShellScript --comment "authentik-return-to-lab: $1" --parameters "file://$TMP/ssm-params.json" --query Command.CommandId --output text)" || return 1
  st=Pending
  for i in $(seq 1 240); do   # 20 minutes
    sleep 5
    aws_ ssm get-command-invocation --command-id "$cid" --instance-id "$IID" --output json > "$TMP/ssm.json" 2>/dev/null || continue
    st="$(jq -r .Status "$TMP/ssm.json")"
    case "$st" in Pending|InProgress|Delayed) : ;; *) break ;; esac
  done
  jq -r '.StandardOutputContent // ""' "$TMP/ssm.json" > "$TMP/ssm.out"
  [ "$st" = Success ] || { echo "  $1 on the AWS host ended as $st: $(jq -r '.StandardErrorContent // ""' "$TMP/ssm.json" | tail -n 3 | cut -c1-300)" >&2; return 1; }
}
release_aws(){
  ssm_run "release the hold" "rm -f /opt/authentik/state/HOLD && systemctl start authentik-sync.timer && systemctl start authentik-sync.service && cat /opt/authentik/state/status.json" || return 1
  [ "$(jq -r .phase "$TMP/ssm.out" 2>/dev/null)" = ok ] || { echo "  after the release the AWS host reports: $(head -c 200 "$TMP/ssm.out")" >&2; return 1; }
  echo "  the hold is gone and the AWS host reports phase ok"
}
AWS_HELD=0; PROVEN=0; LAB_STARTED=0
finish(){
  rc=$?
  if [ "$LAB_STARTED" -eq 1 ] && [ "$PROVEN" -eq 0 ]; then
    # Never leave both copies serving: stop 119 before the AWS host is released.
    printf '\n\033[1;33m== Stopping LXC %s again ==\033[0m\n' "$VMID"
    # 119 ran for a moment, so its copy no longer equals the backup. Removing `restored` makes
    # the next standby run restore again. `armed` is still there: only a proven start removes it.
    locked "cd /opt/authentik && docker compose stop server worker && rm -f /var/lib/authentik-standby/restored" >/dev/null \
      || { printf '\033[1;31mLXC %s did NOT stop, so the AWS host stays held. Stop 119 by hand, then run: %s --profile %s --release-aws\033[0m\n' "$VMID" "$0" "$PROFILE" >&2; rm -rf "$TMP"; exit "$rc"; }
    refresh
  fi
  # A disarm whose ssh failed may still have landed. Released then, the AWS copy would serve
  # with no standby. So read 119 once more, and keep the hold unless it is armed.
  if [ "$LAB_STARTED" -eq 1 ] && [ "$PROVEN" -eq 0 ] && ! lab "/usr/local/sbin/authentik-standby.sh status" 2>/dev/null | grep -Eq '^armed=[0-9]'; then
    printf '\033[1;31mLXC %s is stopped and does not read as armed, so the AWS host STAYS HELD. Follow "abandon a proven return" in docs/runbooks/authentik-aws.md.\033[0m\n' "$VMID" >&2
    rm -rf "$TMP"; exit "$rc"
  fi
  if [ "$AWS_HELD" -eq 1 ] && [ "$PROVEN" -eq 0 ]; then
    printf '\n\033[1;33m== The return did not finish. Releasing the AWS host ==\033[0m\n'
    release_aws || printf '\033[1;31mThe AWS host is STILL HELD. Run: %s --profile %s --release-aws\033[0m\n' "$0" "$PROFILE" >&2
  fi
  rm -rf "$TMP"
  exit "$rc"
}
trap finish EXIT

step "AWS"
GOT="$(aws_ sts get-caller-identity --query Account --output text 2>/dev/null || true)"
[ "$GOT" = "$ACCT" ] || die "profile '$PROFILE' is account '${GOT:-unreadable}', not $ACCT."
aws_ ec2 describe-instances --filters Name=tag:project,Values=petedio-authentik Name=instance-state-name,Values=running --query 'Reservations[].Instances[].InstanceId' --output json > "$TMP/inst.json" || die "could not list the instances."
[ "$(jq 'length' "$TMP/inst.json")" = 1 ] || die "found $(jq 'length' "$TMP/inst.json") running instances tagged project=petedio-authentik, not 1."
IID="$(jq -r '.[0]' "$TMP/inst.json")"
echo "  account $ACCT, host $IID"

aws_ s3 cp "s3://$BUCKET/config/settings.env" "$TMP/settings.env" --only-show-errors || die "could not read s3://$BUCKET/config/settings.env."
ACCEPT="$(sed -n 's/^ACCEPT_RESTORE=//p' "$TMP/settings.env" | head -n 1)"
echo "  accept_restore=$ACCEPT"

if [ "$RELEASE" -eq 1 ]; then
  step "Release the AWS host"
  if [ "$ACCEPT" = "true" ]; then
    echo "  accept_restore is true, so the AWS copy is a rehearsal copy and LXC $VMID is not checked"
  else
    # Released with accept_restore = false, the AWS copy serves. So 119 must be its standby.
    UP="$(lab_running)" || die "could not read LXC $VMID's stack."
    [ -z "$UP" ] || die "LXC $VMID runs: $UP, and accept_restore is '$ACCEPT', so a release would leave two live copies. When the lab is the copy that serves, merge and apply accept_restore = true first. To abandon a return before the name moved, follow \"abandon a proven return\" in docs/runbooks/authentik-aws.md."
    ST="$(lab "/usr/local/sbin/authentik-standby.sh status")" || die "the standby on LXC $VMID is missing or holds a half-done restore."
    if printf '%s\n' "$ST" | grep -q '^armed=no$' || ! printf '%s\n' "$ST" | grep -q '^armed='; then
      die "LXC $VMID is stopped and not armed, so a release would leave the AWS copy with no standby. When the lab is the copy that serves, start 119 and apply accept_restore = true first. To abandon a return before the name moved, follow \"abandon a proven return\" in docs/runbooks/authentik-aws.md."
    fi
    echo "  LXC $VMID: server and worker stopped, $(printf '%s\n' "$ST" | grep '^armed=')"
  fi
  release_aws || die "could not release the hold. On the host: rm /opt/authentik/state/HOLD, then systemctl start authentik-sync."
  exit 0
fi

step "Is LXC $VMID a standby"
UP="$(lab_running)" || die "could not read LXC $VMID's stack."
[ -z "$UP" ] || die "LXC $VMID already runs: $UP. A serving 119 is not a standby, so there is nothing to return to."
lab "/usr/local/sbin/authentik-standby.sh status" > "$TMP/standby.out" || die "the standby on LXC $VMID is missing or holds a half-done restore: $(head -c 200 "$TMP/standby.out")"
grep -Eq '^state=standby$' "$TMP/standby.out" || die "LXC $VMID reports '$(head -n 1 "$TMP/standby.out")', not state=standby. Fix the standby first (journalctl -u authentik-standby)."
grep -Eq '^armed=[0-9]{8}T[0-9]{6}Z$' "$TMP/standby.out" || die "LXC $VMID is not an armed standby ($(grep '^armed=' "$TMP/standby.out" || echo 'no armed line')). This script never arms it. Read \"The markers on 119\" in docs/runbooks/authentik-aws.md."
# accept_restore = false is the repo's statement that the AWS copy is the one that serves. Before
# a cutover it is true, and the AWS database is a rehearsal copy that must never replace the lab's.
[ "$ACCEPT" = "false" ] || die "accept_restore is '$ACCEPT', so the AWS copy is not the serving copy and there is nothing to return. Nothing was changed."
echo "  LXC $VMID: server and worker stopped, $(head -n 1 "$TMP/standby.out"), $(grep '^armed=' "$TMP/standby.out")"

step "Hold the AWS host and stop its server and worker (sign-in pauses here)"
AWS_HELD=1
# A sync run that read no HOLD may still be on its way to `docker compose up`. Stop the timer,
# then wait for that run to end: a oneshot service reads `activating` while it runs. The hold
# file stays as the second guard, for a boot or a hand-started sync.
ssm_run "hold and stop" "echo \"held_at=\$(date -u +%s)\" && echo \"return to lab, started \$(date -u +%FT%TZ)\" > /opt/authentik/state/HOLD && systemctl stop authentik-sync.timer && while [ \"\$(systemctl show -p ActiveState --value authentik-sync.service)\" = activating ]; do sleep 2; done && cd /opt/authentik && docker compose stop server worker >/dev/null && docker compose ps --status running --services" \
  || die "could not hold and stop the AWS host."
HELD_AT="$(sed -n 's/^held_at=//p' "$TMP/ssm.out" | head -n 1)"
case "$HELD_AT" in ''|*[!0-9]*) die "the AWS host did not report when the hold began." ;; esac
if grep -Eq '^(server|worker)$' "$TMP/ssm.out"; then die "after the stop, the AWS host still runs: $(grep -E '^(server|worker)$' "$TMP/ssm.out" | tr '\n' ' ')"; fi
grep -q '^postgresql$' "$TMP/ssm.out" || die "Postgres is not running on the AWS host, so no backup is possible."
echo "  held; read 0 of server and worker running, Postgres running"

step "Last backup on the AWS host"
ssm_run "backup" "systemctl start authentik-backup.service && journalctl -u authentik-backup.service -n 1 --no-pager -o cat" || die "the backup on the AWS host failed."
echo "  $(tail -n 1 "$TMP/ssm.out" | cut -c1-200)"
aws_ s3 cp "s3://$BUCKET/backups/LATEST" "$TMP/LATEST" --only-show-errors || die "could not read backups/LATEST."
WANT="$(sed -n 1p "$TMP/LATEST")"; AWS_COUNTS="$(sed -n 2p "$TMP/LATEST")"
printf '%s' "$WANT" | grep -Eq '^20[0-9]{2}-[0-9]{2}-[0-9]{2} [0-9a-f]{64} [0-9a-f]{64} [0-9]+$' || die "backups/LATEST line 1 is malformed."
printf '%s' "$AWS_COUNTS" | grep -Eq '^users=[0-9]+ groups=[0-9]+ apps=[0-9]+ providers=[0-9]+ events=[0-9]+$' || die "backups/LATEST carries no row counts. Apply environments/authentik from main first."
# The backup script writes nothing on a host with no restored copy, and still exits 0. So prove
# that LATEST is the backup this run asked for: it began after the hold, by the AWS host's clock.
TAKEN="$(sed -n 's/^taken=//p' "$TMP/LATEST" | head -n 1)"
case "$TAKEN" in ''|*[!0-9]*) die "backups/LATEST carries no taken= line. Apply environments/authentik from main first." ;; esac
[ "$TAKEN" -ge "$HELD_AT" ] || die "backups/LATEST was taken before the hold, so it is not the last backup. The return stops here."
echo "  AWS holds: $AWS_COUNTS (backup taken $((TAKEN - HELD_AT)) s after the hold)"

step "Restore that backup on LXC $VMID"
lab "systemctl start authentik-standby.service" || die "the standby restore on LXC $VMID failed. Read: pct exec $VMID -- journalctl -u authentik-standby -n 30"
GOT_LINE="$(lab "cat /var/lib/authentik-standby/restored" 2>/dev/null | sed -n 1p || true)"
[ "$GOT_LINE" = "$WANT" ] || die "LXC $VMID restored '$(printf '%s' "$GOT_LINE" | cut -c1-30)...', not the backup LATEST names."
lab "/usr/local/sbin/authentik-standby.sh status" >/dev/null || die "the standby reports a half-done restore."
PG="$(lab "docker ps --format '{{.Names}}'" | grep -E 'postgres' | head -n 1 || true)"
[ -n "$PG" ] || die "no running Postgres container on LXC $VMID."
# Must equal COUNT_SQL in environments/authentik/files/authentik-sync.sh.
COUNT_SQL="select 'users=' || (select count(*) from authentik_core_user) || ' groups=' || (select count(*) from authentik_core_group) || ' apps=' || (select count(*) from authentik_core_application) || ' providers=' || (select count(*) from authentik_core_provider) || ' events=' || (select count(*) from authentik_events_event);"
LAB_COUNTS="$(printf '%s\n' "$COUNT_SQL" | pve_ssh "$PVE" "pct exec $VMID -- docker exec -i $PG sh -c 'psql -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -tA'" | tr -d '\r\n')" || die "could not read the row counts on LXC $VMID."
echo "  LXC $VMID holds: $LAB_COUNTS"
[ "$LAB_COUNTS" = "$AWS_COUNTS" ] || die "the counts differ. AWS: $AWS_COUNTS. LXC $VMID: $LAB_COUNTS. The return stops here."

step "Start Authentik on LXC $VMID"
# Read the AWS host once more. If its server came back, it may have taken writes after the dump.
ssm_run "read the stack" "cd /opt/authentik && docker compose ps --status running --services" || die "could not read the AWS host's stack."
if grep -Eq '^(server|worker)$' "$TMP/ssm.out"; then die "the AWS host runs its server or worker again, so the backup may be behind it. The return stops here."; fi
echo "  the AWS host is still held; read 0 of server and worker running"
LAB_STARTED=1
locked "/usr/local/sbin/authentik-standby.sh status && cd /opt/authentik && docker compose up -d --no-deps server worker" >/dev/null || die "could not start the server and worker on LXC $VMID."
UP="$(lab_running)" || die "could not read LXC $VMID's stack after the start."
case "$UP" in *server*worker*|*worker*server*) : ;; *) die "expected server and worker running on LXC $VMID, read '${UP:-nothing}'." ;; esac
# Disarm only once both run: a 119 that serves is never a restore target again. Until this line,
# every failure stops 119 and leaves it the armed standby of the AWS copy.
locked "rm -f /var/lib/authentik-standby/armed && date -u +%s > /var/lib/authentik-standby/served-at" || die "could not disarm the standby on LXC $VMID."
PROVEN=1
refresh
echo "  LXC $VMID: server and worker are running (read: $UP)"
echo
echo "RETURN PROVEN: LXC $VMID serves the backup $(printf '%s' "$WANT" | cut -d' ' -f1), and both sides hold $AWS_COUNTS."
echo "The AWS host stays held, so it writes nothing. Sign-in is paused until auth.pdlab.dev moves."
echo "Next: merge the authentik_side = \"lab\" change. The apply on merge moves auth.pdlab.dev."
echo "To abandon the return instead, before the name moves, run these three in order:"
echo "  1. Stop 119: ssh $PVE \"pct exec $VMID -- sh -c 'cd /opt/authentik && docker compose stop server worker'\""
echo "  2. ./scripts/seed-authentik-aws.sh --profile $PROFILE --rearm --discard-lab-writes"
echo "  3. $0 --profile $PROFILE --release-aws"
