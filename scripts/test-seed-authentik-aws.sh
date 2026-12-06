#!/usr/bin/env bash
# test-seed-authentik-aws.sh — drive scripts/seed-authentik-aws.sh against fake ssh, aws, vault and
# curl commands. The cutover gate is what this proves: --final stops LXC 119 before it copies,
# leaves 119 stopped only when the AWS host reports the same copy and the same row counts, and
# starts 119 again on every other ending. Each case prints what it checked. Any failure exits 1.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
SEED="$PWD/scripts/seed-authentik-aws.sh"
[ -f "$SEED" ] || { echo "FAIL: $SEED is missing"; exit 1; }

ROOT="$(mktemp -d)"
trap 'rm -rf "$ROOT"' EXIT
FAKE="$ROOT/bin"; mkdir -p "$FAKE"
PASS=0; FAIL=0
ok()  { PASS=$((PASS + 1)); echo "  ok: $*"; }
bad() { FAIL=$((FAIL + 1)); echo "  FAIL: $*"; }

# ssh: LXC 119. $LAB/state holds running or stopped; $LAB/log records each remote command.
cat > "$FAKE/ssh" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
cmd="${!#}"
echo "$cmd" >> "$LAB/log"
case "$cmd" in
  *"compose stop server worker"*)
    case "$cmd" in *"flock -w 900 /run/authentik-standby.lock"*"rm -f /var/lib/authentik-standby/armed && "*) ;; *) echo "fake ssh: a stop without the lock and the disarm" >&2; exit 2 ;; esac
    rm -f "$LAB/armed"
    [ "${STUCK:-0}" = 1 ] || echo stopped > "$LAB/state" ;;
  *"compose start server worker"*)
    case "$cmd" in *"flock -w 900 /run/authentik-standby.lock"*"authentik-standby.sh status"*) ;; *) echo "fake ssh: a start without the lock and the status check" >&2; exit 2 ;; esac
    [ "${HALF_RESTORE:-0}" = 1 ] && { echo "RESTORING is present"; exit 1; }
    case "$cmd" in *"rm -f /var/lib/authentik-standby/armed"*) rm -f "$LAB/armed" ;; esac
    echo running > "$LAB/state" ;;
  *"> /var/lib/authentik-standby/armed"*)
    case "$cmd" in *"flock -w 900 /run/authentik-standby.lock"*) ;; *) echo "fake ssh: arming without the lock" >&2; exit 2 ;; esac
    [ "${ARM_FAILS:-0}" = 1 ] && exit 1
    printf '%s\n' "$cmd" | sed -n 's/.*echo "\([0-9TZ]*\) .*/\1/p' > "$LAB/armed" ;;
  *"compose ps --status running --services"*) printf 'postgresql\nredis\n'; [ "$(cat "$LAB/state")" = running ] && printf 'server\nworker\n'; exit 0 ;;
  *"cat /opt/authentik/.env"*) printf 'AUTHENTIK_SECRET_KEY=fake\nPG_PASS=fake\n' ;;
  *"docker ps --format"*) printf 'authentik-server-1\nauthentik-postgresql-1\n' ;;
  *"show server_version_num"*) echo 160004 ;;
  *"docker exec -i"*"psql"*) cat > /dev/null; echo "$SRC_COUNTS" ;;
  *pg_dump*) head -c 200000 /dev/zero ;;
  *"tar -czf -"*) echo media ;;
  *) echo "fake ssh: unhandled $cmd" >&2; exit 2 ;;
esac
SH
# aws: the bucket and Parameter Store. The host "restores" whatever READY names, at once.
cat > "$FAKE/aws" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
echo "$*" >> "$LAB/aws.log"
shift 5   # --profile p --region r --no-cli-pager
case "$1 $2" in
  "sts get-caller-identity") echo 847547470418 ;;
  "s3api head-bucket") ;;
  "ssm put-parameter") f="${4#file://}"; jq -r .Value "$f" > "$LAB/param" ;;
  "ssm get-parameter") cat "$LAB/param" ;;
  "s3 cp")
    case "$3 $4" in
      *config/settings.env*) echo "ACCEPT_RESTORE=true" > "$4" ;;
      *" s3://"*migrate/READY) cut -d' ' -f1 "$3" > "$LAB/stamp" ;;
      *" s3://"*) ;;
      *backups/status.json*)
        if [ "${HOST_ERROR:-0}" = 1 ]; then printf '{"phase":"error","detail":"restore check failed","restored_stamp":""}\n' > "$4"
        else printf '{"checked_at":"t","phase":"ok","restored_stamp":"%s","restored_counts":"%s"}\n' "$(cat "$LAB/stamp")" "$DST_COUNTS" > "$4"; fi ;;
      *) echo "fake aws: unhandled cp $3 $4" >&2; exit 2 ;;
    esac ;;
  *) echo "fake aws: unhandled $*" >&2; exit 2 ;;
esac
SH
cat > "$FAKE/vault" <<'SH'
#!/usr/bin/env bash
case "$*" in
  "token lookup") ;;
  *account_id*) echo acct ;;
  *api_token*) echo cf-token ;;
  *) echo "fake vault: unhandled $*" >&2; exit 2 ;;
esac
SH
cat > "$FAKE/curl" <<'SH'
#!/usr/bin/env bash
case "${!#}" in
  *"cfd_tunnel?name="*) echo '{"result":[{"id":"tid"}]}' ;;
  *"/token") echo '{"result":"tunnel-token"}' ;;
  *) echo "fake curl: unhandled ${!#}" >&2; exit 2 ;;
esac
SH
printf '#!/usr/bin/env bash\nexit 0\n' > "$FAKE/sleep"
chmod +x "$FAKE"/*

GOOD="users=3 groups=2 apps=4 providers=4 events=57"
fresh() { export LAB="$ROOT/case$((PASS + FAIL))-$RANDOM"; mkdir -p "$LAB"; echo running > "$LAB/state"; : > "$LAB/log"; : > "$LAB/aws.log"; }
run() { # env assignments and seed arguments; prints the exit code, output goes to $LAB/out
  set +e
  env PATH="$FAKE:$PATH" VAULT_TOKEN=fake SRC_COUNTS="$GOOD" DST_COUNTS="$GOOD" "$@" > "$LAB/out" 2>&1
  echo $?
  set -e
}
state()   { cat "$LAB/state"; }
says()    { grep -q -- "$1" "$LAB/out"; }
stopped_before_dump() { [ "$(grep -n 'compose stop server worker' "$LAB/log" | cut -d: -f1)" -lt "$(grep -n pg_dump "$LAB/log" | cut -d: -f1)" ]; }
uploaded() { grep -q 'migrate/READY' "$LAB/aws.log"; }

echo "case 1: a final copy that matches"
fresh; rc="$(run bash "$SEED" --profile p --final)"
[ "$rc" = 0 ] && says "FINAL COPY PROVEN" && [ "$(state)" = stopped ] && stopped_before_dump && [ -s "$LAB/armed" ] && [ "$(cat "$LAB/armed")" = "$(cat "$LAB/stamp")" ] && ok "exit 0, 119 stopped before the dump, left stopped and armed with this copy's stamp" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"

echo "case 2: a final copy whose counts differ"
fresh; rc="$(run DST_COUNTS="users=3 groups=2 apps=4 providers=4 events=50" bash "$SEED" --profile p --final)"
[ "$rc" = 1 ] && says "the counts differ" && [ "$(state)" = running ] && [ ! -e "$LAB/armed" ] && ok "exit 1, 119 started again and not armed" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"

echo "case 3: a final copy the host fails to restore"
fresh; rc="$(run HOST_ERROR=1 bash "$SEED" --profile p --final)"
[ "$rc" = 1 ] && says "the host reports an error" && [ "$(state)" = running ] && ok "exit 1, 119 started again" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"

echo "case 4: a final copy from a host that reports no counts"
fresh; rc="$(run DST_COUNTS="" bash "$SEED" --profile p --final)"
[ "$rc" = 1 ] && says "reported no row counts" && [ "$(state)" = running ] && ok "exit 1, 119 started again" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"

echo "case 5: a stop that does not take"
fresh; rc="$(run STUCK=1 bash "$SEED" --profile p --final)"
[ "$rc" = 1 ] && says "still runs" && ! uploaded && ! grep -q pg_dump "$LAB/log" && ok "exit 1, nothing dumped or uploaded" || bad "rc=$rc; $(tail -n 3 "$LAB/out")"

echo "case 6: a rehearsal copy never stops 119"
fresh; rc="$(run DST_COUNTS="users=3 groups=2 apps=4 providers=4 events=50" bash "$SEED" --profile p --copy-data)"
[ "$rc" = 0 ] && [ "$(state)" = running ] && ! grep -q 'compose stop' "$LAB/log" && says "the counts may differ" && ok "exit 0, no stop sent, the difference is reported" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"

echo "case 7: --start-lab"
fresh; rc="$(run bash -c 'echo stopped > "$LAB/state"; exec bash "$0" --start-lab' "$SEED")"
[ "$rc" = 0 ] && [ "$(state)" = running ] && [ ! -s "$LAB/aws.log" ] && ok "exit 0, 119 running, no AWS call" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"

echo "case 8: --start-lab over a half-done standby restore"
fresh; rc="$(run HALF_RESTORE=1 bash -c 'echo stopped > "$LAB/state"; exec bash "$0" --start-lab' "$SEED")"
[ "$rc" = 1 ] && [ "$(state)" = stopped ] && says "was NOT started" && ok "exit 1, 119 stays stopped" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"

echo "case 9: --start-lab disarms the standby, and --drill keeps it armed"
fresh; echo S > "$LAB/armed"; rc="$(run bash -c 'echo stopped > "$LAB/state"; exec bash "$0" --start-lab' "$SEED")"
[ "$rc" = 0 ] && [ ! -e "$LAB/armed" ] && ok "--start-lab removed armed" || bad "rc=$rc; $(tail -n 3 "$LAB/out")"
fresh; echo S > "$LAB/armed"; rc="$(run bash -c 'echo stopped > "$LAB/state"; exec bash "$0" --start-lab --drill' "$SEED")"
[ "$rc" = 0 ] && [ "$(state)" = running ] && [ -s "$LAB/armed" ] && ok "--drill started 119 and kept armed" || bad "rc=$rc; $(tail -n 3 "$LAB/out")"

echo "case 10: the final copy matches but arming fails"
fresh; rc="$(run ARM_FAILS=1 bash "$SEED" --profile p --final)"
[ "$rc" = 1 ] && says "could not arm" && [ "$(state)" = running ] && ok "exit 1, 119 started again" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"

echo "test-seed-authentik-aws: $PASS passed, $FAIL failed, across 10 cases."
[ "$FAIL" -eq 0 ] && [ "$PASS" -eq 11 ] || { echo "FAIL: expected 11 checks to pass."; exit 1; }
