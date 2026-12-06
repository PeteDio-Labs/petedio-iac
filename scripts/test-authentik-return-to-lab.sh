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
  "s3 cp") cp "$C/LATEST" "$4" ;;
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
  *"compose start server worker"*)
    case "$cmd" in *"flock -w 900 /run/authentik-standby.lock"*"authentik-standby.sh status"*) ;; *) echo "fake ssh: a start without the lock and the status check" >&2; exit 2 ;; esac
    case "$cmd" in *"rm -f /var/lib/authentik-standby/armed"*) ;; *) echo "fake ssh: a start that does not disarm" >&2; exit 2 ;; esac
    [ "${START_BROKEN:-0}" = 1 ] && { echo half > "$C/lab-state"; exit 0; }
    rm -f "$C/lab-armed"; echo running > "$C/lab-state" ;;
  *"> /var/lib/authentik-standby/armed"*) echo armed > "$C/lab-armed" ;;
  *"compose stop server worker"*) echo stopped > "$C/lab-state" ;;
  *"authentik-standby.sh status"*) [ "${STANDBY_BAD:-0}" = 1 ] && { echo "state=invalid"; exit 0; }; echo "state=standby" ;;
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
fresh() { export C="$ROOT/case$((PASS + FAIL))-$RANDOM"; mkdir -p "$C"; printf '%s\n%s\nversion=2024.12.5\ntaken=900\ncopy=20261210T010203Z\n' "2027-02-28 $(printf '%064d' 3) $(printf '%064d' 4) 4096" "users=3 groups=2 apps=4 providers=4 events=90" > "$C/LATEST"; echo serving > "$C/aws-state"; echo stopped > "$C/lab-state"; : > "$C/aws.log"; : > "$C/ssm.log"; : > "$C/lab.log"; }
run() { set +e; env PATH="$FAKE:$PATH" AWS_COUNTS="$GOOD" LAB_COUNTS="$GOOD" "$@" > "$C/out" 2>&1; echo $?; set -e; }
says() { grep -q -- "$1" "$C/out"; }
aws_state() { cat "$C/aws-state"; }
lab_state() { cat "$C/lab-state"; }

echo "case 1: a return that matches"
fresh; rc="$(run bash "$RET" --profile p)"
[ "$rc" = 0 ] && says "RETURN PROVEN" && [ "$(lab_state)" = running ] && [ "$(aws_state)" = held ] && [ ! -e "$C/lab-armed" ] && ok "exit 0, 119 running and disarmed, AWS still held" || bad "rc=$rc lab=$(lab_state) aws=$(aws_state); $(tail -n 3 "$C/out")"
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
[ "$rc" = 0 ] && [ "$(aws_state)" = serving ] && [ ! -s "$C/lab.log" ] && ok "exit 0, AWS released, 119 untouched" || bad "rc=$rc aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "case 8: the AWS server came back after the dump"
fresh; rc="$(run env AWS_RESTARTED=1 bash "$RET" --profile p)"
[ "$rc" = 1 ] && says "runs its server or worker again" && [ "$(lab_state)" = stopped ] && [ "$(aws_state)" = serving ] && ok "exit 1, 119 never started, AWS released" || bad "rc=$rc lab=$(lab_state) aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "case 9: 119 starts only its server"
fresh; rc="$(run env START_BROKEN=1 bash "$RET" --profile p)"
[ "$rc" = 1 ] && [ "$(lab_state)" = stopped ] && [ "$(aws_state)" = serving ] && [ "$(grep -n 'compose stop server worker' "$C/lab.log" | tail -n 1 | cut -d: -f1)" -gt 0 ] && ok "exit 1, 119 stopped again before AWS was released" || bad "rc=$rc lab=$(lab_state) aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "case 10: the backup exits 0 but writes nothing"
fresh; rc="$(run env BACKUP_NOOP=1 bash "$RET" --profile p)"
[ "$rc" = 1 ] && says "taken before the hold" && [ "$(lab_state)" = stopped ] && [ "$(aws_state)" = serving ] && ok "exit 1 on last night's LATEST, 119 not started, AWS released" || bad "rc=$rc lab=$(lab_state) aws=$(aws_state); $(tail -n 3 "$C/out")"

echo "test-authentik-return-to-lab: $PASS passed, $FAIL failed, across 10 cases."
[ "$FAIL" -eq 0 ] && [ "$PASS" -eq 11 ] || { echo "FAIL: expected 11 checks to pass."; exit 1; }
