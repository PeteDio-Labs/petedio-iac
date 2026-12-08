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
  *"compose up -d --no-deps server worker"*)
    case "$cmd" in *"flock -w 900 /run/authentik-standby.lock"*"authentik-standby.sh status"*) ;; *) echo "fake ssh: a start without the lock and the status check" >&2; exit 2 ;; esac
    [ "${HALF_RESTORE:-0}" = 1 ] && { echo "RESTORING is present"; exit 1; }
    case "$cmd" in *"rm -f /var/lib/authentik-standby/armed"*) rm -f "$LAB/armed"; case "$cmd" in *"> /var/lib/authentik-standby/served-at"*) echo 1700000000 > "$LAB/served" ;; *) echo "fake ssh: a disarm that records no served-at" >&2; exit 2 ;; esac ;; esac
    case "$cmd" in *"rm -f /var/lib/authentik-standby/restored"*) rm -f "$LAB/restored" ;; esac
    echo running > "$LAB/state" ;;
  *"> /var/lib/authentik-standby/armed"*)
    case "$cmd" in *"flock -w 900 /run/authentik-standby.lock"*) ;; *) echo "fake ssh: arming without the lock" >&2; exit 2 ;; esac
    [ "${ARM_FAILS:-0}" = 1 ] && exit 1
    case "$cmd" in *"compose ps --status running --services"*)
      case "$cmd" in *'r=$(docker compose ps --status running --services) && '*) ;; *) echo "fake ssh: the stopped check pipes a read whose failure would pass" >&2; exit 2 ;; esac
      [ "${PS_FAILS_IN_LOCK:-0}" = 1 ] && exit 1
      [ "$(cat "$LAB/state")" = stopped ] || exit 1 ;; esac
    case "$cmd" in *"rm -f /var/lib/authentik-standby/restored /var/lib/authentik-standby/served-at /var/lib/authentik-standby/last.dump /var/lib/authentik-standby/last-media.tar.gz /var/lib/authentik-standby/last.line"*) rm -f "$LAB/restored" "$LAB/served" ;; *) echo "fake ssh: arming without clearing restored, served-at and the kept dump" >&2; exit 2 ;; esac
    printf '%s\n' "$cmd" | sed -n 's/.*echo "\([0-9TZ]*\) .*/\1/p' > "$LAB/armed" ;;
  *"standby=not-installed"*|*"authentik-standby.sh status")
    [ "${NO_STANDBY:-0}" = 1 ] && { echo standby=not-installed; exit 0; }
    echo "state=standby"; if [ -s "$LAB/armed" ]; then echo "armed=$(cat "$LAB/armed")"; else echo "armed=no"; fi
    if [ -s "$LAB/served" ]; then echo "served_at=$(cat "$LAB/served")"; fi ;;
  *"systemctl start --no-block authentik-standby.service"*) ;;
  *"compose ps --status running --services"*) printf 'postgresql\nredis\n'; [ "$(cat "$LAB/state")" = running ] && printf 'server\nworker\n'; exit 0 ;;
  *"AUTHENTIK_HOST:"*"/opt/authentik/docker-compose.yml"*) echo "      AUTHENTIK_HOST: \"${OUTPOST_HOST:-https://auth.pdlab.dev}\"" ;;
  *"cat /opt/authentik/.env"*) printf 'AUTHENTIK_SECRET_KEY=fake\nPG_PASS=fake\n' ;;
  *'docker inspect $(docker compose ps -aq server)'*)
    if [ "${NO_MEDIA_MOUNT:-0}" = 1 ]; then echo '[{"Mounts":[{"Destination":"/templates","Source":"/opt/authentik/custom-templates"}]}]'
    else echo '[{"Mounts":[{"Destination":"/templates","Source":"/opt/authentik/custom-templates"},{"Destination":"/media","Source":"/var/lib/docker/volumes/authentik_authentik_media/_data"}]}]'; fi ;;
  *"docker ps --format"*) printf 'authentik-server-1\nauthentik-postgresql-1\n' ;;
  *"show server_version_num"*) echo 160004 ;;
  *"docker exec -i"*"psql"*) cat > /dev/null; echo "$SRC_COUNTS" ;;
  *pg_dump*) head -c 200000 /dev/zero ;;
  *"tar -czf -"*) case "$cmd" in *"-C /var/lib/docker/volumes/authentik_authentik_media/_data ."*) echo media ;; *) echo "fake ssh: the media tar does not read the server's /media mount" >&2; exit 2 ;; esac ;;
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
      *config/settings.env*) echo "ACCEPT_RESTORE=${ACCEPT:-true}" > "$4" ;;
      *backups/LATEST*) printf '2026-12-06 %064d %064d 2048\nusers=3 groups=2 apps=4 providers=4 events=57\nversion=2024.12.5\ntaken=1\n%s\n' 0 0 "${LATEST_COPY-copy=20261201T000000Z}" > "$4" ;;
      *" s3://"*migrate/READY) cut -d' ' -f1 "$3" > "$LAB/stamp" ;;
      *" s3://"*) ;;
      *backups/status.json*)
        if [ -n "${STATUS_STAMP+x}" ]; then printf '{"phase":"ok","restored_stamp":"%s","accept_restore":"%s"}\n' "$STATUS_STAMP" "${STATUS_ACCEPT:-false}" > "$4"; exit 0; fi
        n="$(( $(cat "$LAB/polls" 2>/dev/null || echo 0) + 1 ))"; echo "$n" > "$LAB/polls"
        if [ "${HOST_ERROR:-0}" = 1 ] || [ "$n" -le "${OLD_ERROR_POLLS:-0}" ]; then printf '{"phase":"error","detail":"restore check failed","restored_stamp":""}\n' > "$4"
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
fresh; echo S > "$LAB/armed"; rc="$(run bash -c 'echo stopped > "$LAB/state"; exec bash "$0" --start-lab' "$SEED")"
[ "$rc" = 0 ] && [ "$(state)" = running ] && [ ! -s "$LAB/aws.log" ] && says "armed=S" && ok "exit 0, the status is printed, 119 running, no AWS call" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"

echo "case 8: --start-lab over a half-done standby restore"
fresh; echo S > "$LAB/armed"; rc="$(run HALF_RESTORE=1 bash -c 'echo stopped > "$LAB/state"; exec bash "$0" --start-lab' "$SEED")"
[ "$rc" = 1 ] && [ "$(state)" = stopped ] && says "was NOT started" && ok "exit 1, 119 stays stopped" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"

echo "case 9: --start-lab disarms the standby, and --drill keeps it armed"
fresh; echo S > "$LAB/armed"; rc="$(run bash -c 'echo stopped > "$LAB/state"; exec bash "$0" --start-lab' "$SEED")"
[ "$rc" = 0 ] && [ ! -e "$LAB/armed" ] && [ -s "$LAB/served" ] && ok "--start-lab removed armed and recorded served-at" || bad "rc=$rc; $(tail -n 3 "$LAB/out")"
fresh; echo S > "$LAB/armed"; echo R > "$LAB/restored"; rc="$(run bash -c 'echo stopped > "$LAB/state"; exec bash "$0" --start-lab --drill' "$SEED")"
[ "$rc" = 0 ] && [ "$(state)" = running ] && [ -s "$LAB/armed" ] && [ ! -e "$LAB/restored" ] && [ ! -e "$LAB/served" ] && ok "--drill started 119, kept armed with no served-at, and cleared restored so the backup is restored again" || bad "rc=$rc; $(tail -n 3 "$LAB/out")"

echo "case 10: the final copy matches but arming fails"
fresh; rc="$(run ARM_FAILS=1 bash "$SEED" --profile p --final)"
[ "$rc" = 1 ] && says "could not arm" && [ "$(state)" = running ] && ok "exit 1, 119 started again" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"

echo "case 11: --start-lab on a stopped 119 that nobody armed"
fresh; rc="$(run bash -c 'echo stopped > "$LAB/state"; exec bash "$0" --start-lab' "$SEED")"
[ "$rc" = 1 ] && [ "$(state)" = stopped ] && says "not an armed standby" && ! grep -q 'compose up -d' "$LAB/log" && ok "exit 1, no start sent, the reason names --force" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"
fresh; rc="$(run bash -c 'echo stopped > "$LAB/state"; exec bash "$0" --start-lab --force' "$SEED")"
[ "$rc" = 0 ] && [ "$(state)" = running ] && ok "--force starts it" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"
fresh; rc="$(run NO_STANDBY=1 bash -c 'echo stopped > "$LAB/state"; exec bash "$0" --start-lab' "$SEED")"
[ "$rc" = 0 ] && [ "$(state)" = running ] && ok "a guest with no standby installed starts as before" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"

echo "case 12: --rearm"
fresh; rc="$(run ACCEPT=false STATUS_STAMP=20261205T000000Z bash -c 'echo stopped > "$LAB/state"; echo R > "$LAB/restored"; exec bash "$0" --profile p --rearm' "$SEED")"
[ "$rc" = 0 ] && [ "$(cat "$LAB/armed")" = 20261205T000000Z ] && [ ! -e "$LAB/restored" ] && [ "$(state)" = stopped ] && ok "exit 0, armed with the copy the AWS host reports, not the older one LATEST names, restored cleared, 119 left stopped" || bad "rc=$rc; $(tail -n 3 "$LAB/out")"
fresh; rc="$(run bash -c 'echo stopped > "$LAB/state"; exec bash "$0" --profile p --rearm' "$SEED")"
[ "$rc" = 1 ] && [ ! -e "$LAB/armed" ] && says "not declared the serving copy" && ok "refused while accept_restore is true" || bad "rc=$rc; $(tail -n 3 "$LAB/out")"
fresh; rc="$(run ACCEPT=false STATUS_STAMP=20261205T000000Z bash "$SEED" --profile p --rearm)"
[ "$rc" = 1 ] && [ ! -e "$LAB/armed" ] && says "never a restore target" && ok "refused while 119 serves" || bad "rc=$rc; $(tail -n 3 "$LAB/out")"
fresh; rc="$(run ACCEPT=false STATUS_STAMP= bash -c 'echo stopped > "$LAB/state"; exec bash "$0" --profile p --rearm' "$SEED")"
[ "$rc" = 1 ] && [ ! -e "$LAB/armed" ] && says "no restored_stamp" && ok "refused when the AWS host names no copy" || bad "rc=$rc; $(tail -n 3 "$LAB/out")"

echo "case 13: the host still shows an error from an earlier copy on the first polls"
fresh; rc="$(run OLD_ERROR_POLLS=3 bash "$SEED" --profile p --final)"
[ "$rc" = 0 ] && says "FINAL COPY PROVEN" && [ "$(state)" = stopped ] && ok "exit 0: the old error is waited out and the copy is proven" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"

echo "case 14: --rearm on a 119 that served as a live copy"
fresh; rc="$(run ACCEPT=false STATUS_STAMP=20261205T000000Z bash -c 'echo stopped > "$LAB/state"; echo 1700000000 > "$LAB/served"; exec bash "$0" --profile p --rearm' "$SEED")"
[ "$rc" = 1 ] && [ ! -e "$LAB/armed" ] && says "do NOT re-arm" && ok "refused: accept_restore is false, but 119 served after it was last armed" || bad "rc=$rc; $(tail -n 3 "$LAB/out")"
fresh; rc="$(run ACCEPT=false STATUS_STAMP=20261205T000000Z bash -c 'echo stopped > "$LAB/state"; echo 1700000000 > "$LAB/served"; exec bash "$0" --profile p --rearm --discard-lab-writes' "$SEED")"
[ "$rc" = 0 ] && [ -s "$LAB/armed" ] && [ ! -e "$LAB/served" ] && ok "--discard-lab-writes arms it and clears served-at" || bad "rc=$rc; $(tail -n 3 "$LAB/out")"

fresh; rc="$(run ACCEPT=false STATUS_STAMP=20261205T000000Z PS_FAILS_IN_LOCK=1 bash -c 'echo stopped > "$LAB/state"; exec bash "$0" --profile p --rearm' "$SEED")"
[ "$rc" = 1 ] && [ ! -e "$LAB/armed" ] && says "Nothing was armed" && ok "a failed read of the stack inside the lock arms nothing" || bad "rc=$rc; $(tail -n 3 "$LAB/out")"

echo "case 15: a copy from a 119 that is not the serving copy"
fresh; rc="$(run bash -c 'echo stopped > "$LAB/state"; echo 20261201T000000Z > "$LAB/armed"; exec bash "$0" --profile p --final' "$SEED")"
[ "$rc" = 1 ] && [ "$(state)" = stopped ] && ! uploaded && ! grep -q pg_dump "$LAB/log" && says "not the copy that serves" && ok "--final refuses a stopped 119: nothing dumped, uploaded or started" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"
fresh; echo 20261201T000000Z > "$LAB/armed"; rc="$(run bash "$SEED" --profile p --copy-data)"
[ "$rc" = 1 ] && ! uploaded && says "armed standby of a cutover" && ok "--copy-data refuses a 119 that runs while armed" || bad "rc=$rc; $(tail -n 3 "$LAB/out")"

echo "case 17: the server on 119 has no /media mount"
fresh; rc="$(run NO_MEDIA_MOUNT=1 bash "$SEED" --profile p --final)"
[ "$rc" = 1 ] && says "no /media mount" && ! uploaded && [ "$(state)" = running ] && ok "exit 1, nothing uploaded, 119 started again" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"

echo "case 18: the LDAP outpost on 119 asks the local server"
fresh; rc="$(run OUTPOST_HOST=http://server:9000 bash "$SEED" --profile p --final)"
[ "$rc" = 1 ] && says "LDAP would fail" && [ "$(state)" = running ] && ! grep -q 'compose stop' "$LAB/log" && ! uploaded && ok "--final refuses before any stop, and 119 keeps serving" || bad "rc=$rc state=$(state); $(tail -n 3 "$LAB/out")"

echo "case 16: flags that belong to another mode"
fresh; rc="$(run bash "$SEED" --profile p --drill)"
[ "$rc" = 2 ] && [ ! -s "$LAB/aws.log" ] && [ ! -s "$LAB/log" ] && ok "--drill without --start-lab exits 2 before any call" || bad "rc=$rc; $(tail -n 3 "$LAB/out")"
fresh; rc="$(run bash "$SEED" --profile p --rearm --final)"
[ "$rc" = 2 ] && [ ! -s "$LAB/aws.log" ] && [ ! -s "$LAB/log" ] && ok "--rearm with --final exits 2 before any call" || bad "rc=$rc; $(tail -n 3 "$LAB/out")"

echo "test-seed-authentik-aws: $PASS passed, $FAIL failed, across 18 cases."
[ "$FAIL" -eq 0 ] && [ "$PASS" -eq 28 ] || { echo "FAIL: expected 28 checks to pass."; exit 1; }
