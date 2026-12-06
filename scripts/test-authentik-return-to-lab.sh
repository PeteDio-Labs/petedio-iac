#!/usr/bin/env bash
# test-authentik-return-to-lab.sh — drive scripts/authentik-return-to-lab.sh against fake aws and
# ssh commands. It proves the gate of the planned return: LXC 119 starts only after it restored
# the exact backup the held AWS host wrote and the row counts match, and every other ending
# releases the AWS host. Each case prints what it checked. Any failure exits 1.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
RET="$PWD/scripts/authentik-return-to-lab.sh"
[ -f "$RET" ] || { echo "FAIL: $RET is missing"; exit 1; }
ROOT="$(mktemp -d)"; trap 'rm -rf "$ROOT"' EXIT
FAKE="$ROOT/bin"; mkdir -p "$FAKE"
PASS=0; FAIL=0
ok()  { PASS=$((PASS + 1)); echo "  ok: $*"; }
bad() { FAIL=$((FAIL + 1)); echo "  FAIL: $*"; }

# aws: $C/aws-state is serving or held. An SSM command acts on it and leaves its result in $C/ssm.json.
cat > "$FAKE/aws" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
shift 5
echo "$*" >> "$C/aws.log"
L1="2027-03-01 $(printf '%064d' 1) $(printf '%064d' 2) 4096"
case "$1 $2" in
  "sts get-caller-identity") echo 847547470418 ;;
  "ec2 describe-instances") echo '["i-0abc"]' ;;
  "s3 cp") case "$3" in *config/settings.env) echo "ACCEPT_RESTORE=${ACCEPT:-false}" > "$4" ;; *) cp "$C/LATEST" "$4" ;; esac ;;
  "ssm send-command")
    f=""; for a in "$@"; do case "$a" in file://*) f="${a#file://}" ;; esac; done
    cmd="$(jq -r '.commands[1]' "$f")"; echo "$cmd" >> "$C/ssm.log"; st=Success; out=""
    case "$cmd" in
      *"> /opt/authentik/state/HOLD"*)
        case "$cmd" in *"systemctl stop authentik-sync.timer"*"ActiveState --value authentik-sync.service"*"compose stop server worker"*) ;; *) st=Failed ;; esac
        echo held > "$C/aws-state"; out="$(printf 'held_at=1000\npostgresql\nredis\n')"; [ "${AWS_STUCK:-0}" = 1 ] && out="$(printf 'held_at=1000\npostgresql\nserver\n')" ;;
      "cd /opt/authentik && docker compose ps --status running --services") out="$(printf 'postgresql\nredis\n')"; [ "${AWS_RESTARTED:-0}" = 1 ] && out="$(printf 'postgresql\nserver\nworker\n')" ;;
      *authentik-backup.service*) if [ "${FAIL_BACKUP:-0}" = 1 ]; then st=Failed; elif [ "${BACKUP_NOOP:-0}" = 1 ]; then out="authentik-backup: no restored copy"; else printf '%s\n%s\nversion=2024.12.5\ntaken=1060\ncopy=20261210T010203Z\n' "$L1" "$AWS_COUNTS" > "$C/LATEST"; out="authentik-backup: wrote backups"; fi ;;
      *"rm -f /opt/authentik/state/HOLD"*)
        case "$cmd" in *"systemctl start authentik-sync.timer"*) ;; *) st=Failed ;; esac
        echo serving > "$C/aws-state"; out='{"phase":"ok"}' ;;
      *) st=Failed ;;
    esac
    jq -n --arg s "$st" --arg o "$out" '{Status: $s, StandardOutputContent: $o, StandardErrorContent: ""}' > "$C/ssm.json"
    echo cmd-1 ;;
  "ssm get-command-invocation") cat "$C/ssm.json" ;;
  *) echo "fake aws: unhandled $*" >&2; exit 2 ;;
esac
SH
cat > "$FAKE/ssh" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
cmd="${!#}"
echo "$cmd" >> "$C/lab.log"
case "$cmd" in
  *"compose ps --status running --services"*) printf 'postgresql\nldap\n'; [ "$(cat "$C/lab-state")" = running ] && printf 'server\nworker\n'; [ "$(cat "$C/lab-state")" = half ] && printf 'server\n'; exit 0 ;;
  *"compose up -d --no-deps server worker"*)
    case "$cmd" in *"flock -w 900 /run/authentik-standby.lock"*"authentik-standby.sh status"*) ;; *) echo "fake ssh: a start without the lock and the status check" >&2; exit 2 ;; esac
    case "$cmd" in *"rm -f /var/lib/authentik-standby/armed"*) echo "fake ssh: a start that disarms before the start is proven" >&2; exit 2 ;; esac
    [ "${START_BROKEN:-0}" = 1 ] && { echo half > "$C/lab-state"; exit 0; }
    echo running > "$C/lab-state" ;;
  *"> /var/lib/authentik-standby/armed"*) echo "fake ssh: the return script must never arm 119" >&2; exit 2 ;;
  *"rm -f /var/lib/authentik-standby/armed"*)
    case "$cmd" in *"flock -w 900 /run/authentik-standby.lock"*) ;; *) echo "fake ssh: a disarm without the lock" >&2; exit 2 ;; esac
    [ "${DISARM_FAILS:-0}" = 1 ] && exit 1
    [ "${DISARM_LANDS_BUT_FAILS:-0}" = 1 ] && { rm -f "$C/lab-armed"; exit 255; }
    case "$cmd" in *"> /var/lib/authentik-standby/served-at"*) ;; *) echo "fake ssh: a disarm that records no served-at" >&2; exit 2 ;; esac
    rm -f "$C/lab-armed"; echo 1 > "$C/lab-served" ;;
  *"compose stop server worker"*)
    case "$cmd" in *"rm -f /var/lib/authentik-standby/restored"*) rm -f "$C/lab-restored" ;; esac
    echo stopped > "$C/lab-state" ;;
  *"systemctl start --no-block authentik-standby.service"*) ;;
  *"authentik-standby.sh status"*) [ "${STANDBY_BAD:-0}" = 1 ] && { echo "state=invalid"; exit 0; }
    if [ "$(cat "$C/lab-state")" = stopped ] && [ ! -s "$C/lab-armed" ]; then echo "state=disarmed"; else echo "state=standby"; fi
    if [ -s "$C/lab-armed" ]; then echo "armed=$(cat "$C/lab-armed")"; else echo "armed=no"; fi ;;
  *"systemctl start authentik-standby.service"*) [ -s "$C/lab-armed" ] || { echo "fake ssh: a restore asked of a disarmed standby" >&2; exit 2; }; if [ "${WRONG_DUMP:-0}" = 1 ]; then echo "2027-02-27 x y 1" > "$C/lab-restored"; else sed -n 1p "$C/LATEST" > "$C/lab-restored"; fi ;;
  *"cat /var/lib/authentik-standby/restored"*) cat "$C/lab-restored" ;;
  *"docker ps --format"*) echo authentik-postgresql-1 ;;
  *"docker exec -i"*psql*) cat > /dev/null; echo "$LAB_COUNTS" ;;
  *) echo "fake ssh: unhandled $cmd" >&2; exit 2 ;;
esac
SH
printf '#!/usr/bin/env bash\nexit 0\n' > "$FAKE/sleep"
chmod +x "$FAKE"/*

GOOD="users=3 groups=2 apps=4 providers=4 events=90"
fresh() { export C="$ROOT/case$((PASS + FAIL))-$RANDOM"; mkdir -p "$C"; printf '%s\n%s\nversion=2024.12.5\ntaken=900\ncopy=20261210T010203Z\n' "2027-02-28 $(printf '%064d' 3) $(printf '%064d' 4) 4096" "users=3 groups=2 apps=4 providers=4 events=90" > "$C/LATEST"; echo serving > "$C/aws-state"; echo stopped > "$C/lab-state"; echo 20261210T010203Z > "$C/lab-armed"; : > "$C/aws.log"; : > "$C/ssm.log"; : > "$C/lab.log"; }
run() { set +e; env PATH="$FAKE:$PATH" AWS_COUNTS="$GOOD" LAB_COUNTS="$GOOD" "$@" > "$C/out" 2>&1; echo $?; set -e; }
says() { grep -q -- "$1" "$C/out"; }
aws_state() { cat "$C/aws-state"; }
lab_state() { cat "$C/lab-state"; }

echo "case 1: a return that matches"
fresh; rc="$(run bash "$RET" --profile p)"
[ "$rc" = 0 ] && says "RETURN PROVEN" && [ "$(lab_state)" = running ] && [ "$(aws_state)" = held ] && [ ! -e "$C/lab-armed" ] && [ -s "$C/lab-served" ] && ok "exit 0, 119 running, disarmed and marked as having served, AWS still held" || bad "rc=$rc lab=$(lab_state) aws=$(aws_state); $(tail -n 3 "$C/out")"
[ "$(grep -n 'state/HOLD' "$C/ssm.log" | head -n 1 | cut -d: -f1)" -lt "$(grep -n authentik-backup "$C/ssm.log" | cut -d: -f1)" ] && ok "the hold came before the backup" || bad "order: $(cat "$C/ssm.log" | cut -c1-60)"

echo "case 2: counts that differ"
fresh; rc="$(run env LAB_COUNTS="users=3 groups=2 apps=4 providers=4 events=80" bash "$RET" --profile p)"
[ "$rc" = 1 ] && says "the counts differ" && [ "$(lab_state)" = stopped ] && [ "$(aws_state)" = serving ] && ok "exit 1, 119 not started, AWS released" || bad "rc=$rc lab=$(lab_state) aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "case 3: the backup fails"
fresh; rc="$(run env FAIL_BACKUP=1 bash "$RET" --profile p)"
[ "$rc" = 1 ] && [ "$(lab_state)" = stopped ] && [ "$(aws_state)" = serving ] && ok "exit 1, 119 not started, AWS released" || bad "rc=$rc lab=$(lab_state) aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "case 4: 119 restored a different dump"
fresh; rc="$(run env WRONG_DUMP=1 bash "$RET" --profile p)"
[ "$rc" = 1 ] && says "not the backup LATEST names" && [ "$(lab_state)" = stopped ] && [ "$(aws_state)" = serving ] && ok "exit 1, 119 not started, AWS released" || bad "rc=$rc lab=$(lab_state) aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "case 5: the standby is not ready"
fresh; rc="$(run env STANDBY_BAD=1 bash "$RET" --profile p)"
[ "$rc" = 1 ] && says "not state=standby" && [ ! -s "$C/ssm.log" ] && ok "exit 1 before any command reached the AWS host" || bad "rc=$rc; $(tail -n 3 "$C/out")"

echo "case 6: the AWS stop does not take"
fresh; rc="$(run env AWS_STUCK=1 bash "$RET" --profile p)"
[ "$rc" = 1 ] && says "still runs" && [ "$(lab_state)" = stopped ] && [ "$(aws_state)" = serving ] && ! grep -q authentik-backup "$C/ssm.log" && ok "exit 1, no backup, AWS released" || bad "rc=$rc aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "case 7: --release-aws"
fresh; echo held > "$C/aws-state"; rc="$(run bash "$RET" --profile p --release-aws)"
[ "$rc" = 0 ] && [ "$(aws_state)" = serving ] && [ "$(lab_state)" = stopped ] && [ -s "$C/lab-armed" ] && ok "exit 0, AWS released beside a stopped, armed 119" || bad "rc=$rc aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "case 8: the AWS server came back after the dump"
fresh; rc="$(run env AWS_RESTARTED=1 bash "$RET" --profile p)"
[ "$rc" = 1 ] && says "runs its server or worker again" && [ "$(lab_state)" = stopped ] && [ "$(aws_state)" = serving ] && ok "exit 1, 119 never started, AWS released" || bad "rc=$rc lab=$(lab_state) aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "case 9: 119 starts only its server"
fresh; rc="$(run env START_BROKEN=1 bash "$RET" --profile p)"
[ "$rc" = 1 ] && [ "$(lab_state)" = stopped ] && [ "$(aws_state)" = serving ] && [ "$(grep -n 'compose stop server worker' "$C/lab.log" | tail -n 1 | cut -d: -f1)" -gt 0 ] && [ -s "$C/lab-armed" ] && [ ! -e "$C/lab-restored" ] && ok "exit 1, 119 stopped again before AWS was released, still armed, restored cleared" || bad "rc=$rc lab=$(lab_state) aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "case 10: the backup exits 0 but writes nothing"
fresh; rc="$(run env BACKUP_NOOP=1 bash "$RET" --profile p)"
[ "$rc" = 1 ] && says "taken before the hold" && [ "$(lab_state)" = stopped ] && [ "$(aws_state)" = serving ] && ok "exit 1 on last night's LATEST, 119 not started, AWS released" || bad "rc=$rc lab=$(lab_state) aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "case 11: a return asked before the cutover, with 119 stopped for maintenance"
fresh; rm "$C/lab-armed"; rc="$(run env ACCEPT=true bash "$RET" --profile p)"
[ "$rc" = 1 ] && says "not state=standby" && [ ! -s "$C/ssm.log" ] && ! grep -q 'authentik-standby.service' "$C/lab.log" && ok "exit 1: a disarmed 119 is refused, no command reached AWS, no restore ran" || bad "rc=$rc; $(tail -n 3 "$C/out")"
fresh; rc="$(run env ACCEPT=true bash "$RET" --profile p)"
[ "$rc" = 1 ] && says "not the serving copy" && [ ! -s "$C/ssm.log" ] && ! grep -q 'authentik-standby.service' "$C/lab.log" && ok "exit 1: accept_restore = true is refused even with 119 armed" || bad "rc=$rc; $(tail -n 3 "$C/out")"

echo "case 12: the start is proven but the disarm fails"
fresh; rc="$(run env DISARM_FAILS=1 bash "$RET" --profile p)"
[ "$rc" = 1 ] && [ "$(lab_state)" = stopped ] && [ -s "$C/lab-armed" ] && [ "$(aws_state)" = serving ] && ok "exit 1, 119 stopped and still armed, AWS released" || bad "rc=$rc lab=$(lab_state) aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "case 15: the disarm lands but its ssh reports a failure"
fresh; rc="$(run env DISARM_LANDS_BUT_FAILS=1 bash "$RET" --profile p)"
[ "$rc" = 1 ] && [ "$(lab_state)" = stopped ] && [ ! -e "$C/lab-armed" ] && [ "$(aws_state)" = held ] && says "STAYS HELD" && ok "exit 1, 119 stopped and disarmed, so AWS is not released" || bad "rc=$rc lab=$(lab_state) aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "case 13: --release-aws while accept_restore is false"
fresh; echo held > "$C/aws-state"; echo running > "$C/lab-state"; rm "$C/lab-armed"; rc="$(run bash "$RET" --profile p --release-aws)"
[ "$rc" = 1 ] && [ "$(aws_state)" = held ] && says "two live copies" && ok "refused while 119 serves: AWS stays held" || bad "rc=$rc aws=$(aws_state); $(tail -n 3 "$C/out")"
fresh; echo held > "$C/aws-state"; rm "$C/lab-armed"; rc="$(run bash "$RET" --profile p --release-aws)"
[ "$rc" = 1 ] && [ "$(aws_state)" = held ] && says "no standby" && says "abandon a proven return" && ok "refused while 119 is stopped and disarmed: AWS stays held, the reason names the runbook section" || bad "rc=$rc aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "case 14: --release-aws while accept_restore is true, for a second cutover"
fresh; echo held > "$C/aws-state"; echo running > "$C/lab-state"; rm "$C/lab-armed"; rc="$(run env ACCEPT=true bash "$RET" --profile p --release-aws)"
[ "$rc" = 0 ] && [ "$(aws_state)" = serving ] && [ "$(lab_state)" = running ] && ok "exit 0: the rehearsal copy is released while the lab serves" || bad "rc=$rc aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "test-authentik-return-to-lab: $PASS passed, $FAIL failed, across 15 cases."
[ "$FAIL" -eq 0 ] && [ "$PASS" -eq 18 ] || { echo "FAIL: expected 18 checks to pass."; exit 1; }
