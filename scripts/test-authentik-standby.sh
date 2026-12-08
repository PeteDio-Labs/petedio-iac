#!/usr/bin/env bash
# test-authentik-standby.sh — drive ansible/roles/authentik-standby/files/authentik-standby.sh
# against a fake docker. The standby gate is what this proves: it never restores over a database
# that serves or that nobody armed, a bad digest, a version skew or an old Postgres changes nothing, a restore that dies halfway reads
# as invalid, and a stale backup exits non-zero. Each case prints what it checked. Any failure exits 1.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
SB="$PWD/ansible/roles/authentik-standby/files/authentik-standby.sh"
[ -f "$SB" ] || { echo "FAIL: $SB is missing"; exit 1; }

ROOT="$(mktemp -d)"
trap 'rm -rf "$ROOT"' EXIT
FAKE="$ROOT/bin"; mkdir -p "$FAKE"
PASS=0; FAIL=0
ok()  { PASS=$((PASS + 1)); echo "  ok: $*"; }
bad() { FAIL=$((FAIL + 1)); echo "  FAIL: $*"; }

# docker: `compose ps` answers from $C/running, `run <aws image> s3 cp` copies from $C/s3 into
# the state dir's dl/, and `compose exec` answers the restore checks. Every call is logged.
cat > "$FAKE/docker" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
echo "$*" >> "$C/docker.log"
all="$*"
case "$all" in
  *"ps --status running --services"*) cat "$C/running"; exit 0 ;;
  *"ps -aq server"*) [ "${NO_SERVER_CONTAINER:-0}" = 1 ] || echo abc123; exit 0 ;;
  inspect\ *) case "$all" in *'eq .Destination "/media"'*) ;; *) echo "fake docker: an inspect that does not ask for the /media mount" >&2; exit 2 ;; esac
    [ "${NO_MEDIA_MOUNT:-0}" = 1 ] || echo "$MEDIA_VOL"; exit 0 ;;
  run\ *"s3 cp"*)
    src=""; dst=""; prev=""
    for a in "$@"; do case "$a" in s3://*) src="${a#s3://*/}" ;; /dl/*) dst="${a#/dl/}" ;; esac; done
    [ -f "$C/s3/$src" ] || { echo "fatal error: 404 $src" >&2; exit 1; }
    cp "$C/s3/$src" "$STANDBY_STATE_DIR/dl/$dst"
    # START_DURING_DOWNLOAD=1: someone starts the server while the dump downloads.
    case "$src" in *authentik.dump) [ "${START_DURING_DOWNLOAD:-0}" = 1 ] && printf 'server\nworker\n' >> "$C/running" ;; esac
    exit 0 ;;
  *"up -d --wait postgresql"*) exit 0 ;;
  *server_version_num*) echo "${PGVER:-160004}" ;;
  *pg_dump*) head -c 200000 /dev/zero ;;
  *pg_restore*) cat > /dev/null; [ "${FAIL_RESTORE:-0}" = 1 ] && exit 1; exit 0 ;;
  *information_schema*) echo 120 ;;
  *authentik_core_user*) echo 3 ;;
  *dropdb*) exit 0 ;;
  *) echo "fake docker: unhandled $all" >&2; exit 2 ;;
esac
SH
chmod +x "$FAKE"/*

fresh() { # $1 "serving" or "stopped"
  export C="$ROOT/case$((PASS + FAIL))-$RANDOM"
  export STANDBY_CONF="$C/standby.conf" STANDBY_STATE_DIR="$C/state" STANDBY_KEYS="$C/aws.env"
  export AUTHENTIK_DIR="$C/opt" TEXTFILE_DIR="$C/textfile" APP_UID="$(id -u)" STANDBY_LOCK="$C/lock"
  # The media lives in a volume directory outside the compose directory, as on LXC 119.
  export MEDIA_VOL="$C/volumes/authentik_authentik_media/_data"
  mkdir -p "$C/s3/backups" "$AUTHENTIK_DIR" "$MEDIA_VOL" "$TEXTFILE_DIR"
  : > "$C/docker.log"; echo "old" > "$MEDIA_VOL/old.png"; printf 'services:\n  server:\n    image: ghcr.io/goauthentik/server:2024.12.5\n' > "$AUTHENTIK_DIR/docker-compose.yml"
  printf 'BUCKET=b\nAWS_REGION=us-east-2\nAWS_CLI_IMAGE=aws-cli:test\nMAX_BACKUP_AGE_HOURS=40\n' > "$STANDBY_CONF"
  echo "AWS_ACCESS_KEY_ID=fake" > "$STANDBY_KEYS"
  printf 'postgresql\nredis\nldap\n' > "$C/running"
  [ "$1" = serving ] && printf 'server\nworker\n' >> "$C/running"
  # Armed by a cutover copy from 2026-01-01, an hour ago.
  mkdir -p "$STANDBY_STATE_DIR"; echo "20260101T000000Z $(( $(date -u +%s) - 3600 ))" > "$STANDBY_STATE_DIR/armed"
  return 0
}
offer() { # $1 day, $2 "bad" to corrupt the dump digest; $OFFER_VERSION overrides the version line
  mkdir -p "$C/s3/backups/$1" "$C/media-src"
  echo "dump $1" > "$C/s3/backups/$1/authentik.dump"
  echo "icon $1" > "$C/media-src/icon.png"
  tar -czf "$C/s3/backups/$1/media.tar.gz" -C "$C/media-src" .
  d="$(sha256sum "$C/s3/backups/$1/authentik.dump" | cut -d' ' -f1)"
  [ "${2:-}" = bad ] && d="$(printf '%064d' 0)"
  printf '%s %s %s %s\n' "$1" "$d" "$(sha256sum "$C/s3/backups/$1/media.tar.gz" | cut -d' ' -f1)" 2048 > "$C/s3/backups/LATEST"
  printf 'users=3 groups=2 apps=4 providers=4 events=57\nversion=%s\ntaken=%s\n' "${OFFER_VERSION:-2024.12.5}" "$(date -u +%s)" >> "$C/s3/backups/LATEST"
  echo "copy=${OFFER_COPY:-20260101T000000Z}" >> "$C/s3/backups/LATEST"
}
run() { set +e; env PATH="$FAKE:$PATH" "$@" bash "$SB" > "$C/out" 2>&1; echo $?; set -e; }
says()     { grep -q -- "$1" "$C/out"; }
dropped()  { grep -q dropdb "$C/docker.log"; }
metric()   { sed -n "s/^$1 //p" "$TEXTFILE_DIR/authentik_standby.prom"; }
restored() { cat "$STANDBY_STATE_DIR/restored" 2>/dev/null | cut -d' ' -f1; }
TODAY="$(date -u +%F)"

echo "case 1: 119 serves"
fresh serving; offer "$TODAY"
rc="$(run env)"
[ "$rc" = 0 ] && says "serving:" && ! dropped && ! grep -q "^run " "$C/docker.log" && [ "$(metric authentik_standby_serving)" = 1 ] && ok "exit 0, no download, nothing dropped, metric says serving" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 2: no AWS key"
fresh stopped; offer "$TODAY"; rm "$STANDBY_KEYS"
rc="$(run env)"
[ "$rc" = 1 ] && says "aws.env is missing" && ! dropped && [ "$(metric authentik_standby_last_ok_run_timestamp_seconds)" = 0 ] && ok "exit 1, nothing dropped, the run does not count as ok" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 3: a first restore, then the same backup again"
fresh stopped; offer "$TODAY"
rc="$(run env)"
[ "$rc" = 0 ] && [ "$(restored)" = "$TODAY" ] && ls "$STANDBY_STATE_DIR"/pre-standby-20260101T000000Z-*.dump >/dev/null 2>&1 && [ -s "$STANDBY_STATE_DIR/last.dump" ] && [ -f "$MEDIA_VOL/icon.png" ] && [ ! -e "$MEDIA_VOL/old.png" ] && [ ! -e "$STANDBY_STATE_DIR/RESTORING" ] && [ -d "$MEDIA_VOL" ] && [ ! -e "$AUTHENTIK_DIR/media" ] \
  && ok "restored, cutover database kept, media replaced inside the volume directory, no RESTORING left" || bad "rc=$rc restored=$(restored); $(tail -n 3 "$C/out")"
[ "$(metric authentik_standby_valid)" = 1 ] && [ "$(metric authentik_standby_backup_day_timestamp_seconds)" = "$(date -u -d "$TODAY" +%s)" ] && [ "$(metric authentik_standby_last_ok_run_timestamp_seconds)" -gt 0 ] && ok "metrics say valid, with the backup day and the run time" || bad "metrics: $(cat "$TEXTFILE_DIR/authentik_standby.prom" | grep -v '^#' | tr '\n' ' ')"
: > "$C/docker.log"
rc="$(run env)"
[ "$rc" = 0 ] && says "already restored" && ! dropped && ok "second run restores nothing" || bad "rc=$rc; $(tail -n 2 "$C/out")"
rc="$(set +e; env PATH="$FAKE:$PATH" bash "$SB" status > "$C/out" 2>&1; echo $?)"
[ "$rc" = 0 ] && says "state=standby" && ok "status prints state=standby and exits 0" || bad "status rc=$rc; $(cat "$C/out")"

echo "case 4: a dump whose digest does not match"
fresh stopped; offer "$TODAY" bad
rc="$(run env)"
[ "$rc" = 1 ] && says "does not match the digest" && ! dropped && [ -f "$MEDIA_VOL/old.png" ] && ok "exit 1, nothing dropped, media untouched" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 5: a Postgres older than 16"
fresh stopped; offer "$TODAY"
rc="$(run env PGVER=120011)"
[ "$rc" = 1 ] && says "runs Postgres 120011" && ! dropped && ok "exit 1, nothing dropped" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 6: a restore that dies halfway, then a good run"
fresh stopped; offer "$TODAY"
rc="$(run env FAIL_RESTORE=1)"
[ "$rc" = 1 ] && [ -e "$STANDBY_STATE_DIR/RESTORING" ] && [ -z "$(restored)" ] && [ "$(metric authentik_standby_valid)" = 0 ] && ok "exit 1, RESTORING left, metric says not valid" || bad "rc=$rc; $(tail -n 2 "$C/out")"
rc="$(set +e; env PATH="$FAKE:$PATH" bash "$SB" status > "$C/out" 2>&1; echo $?)"
[ "$rc" = 1 ] && says "must not serve" && ok "status exits 1 while RESTORING is present" || bad "status rc=$rc; $(cat "$C/out")"
rc="$(run env)"
[ "$rc" = 0 ] && [ ! -e "$STANDBY_STATE_DIR/RESTORING" ] && [ "$(restored)" = "$TODAY" ] && ok "the next run restores again and clears RESTORING" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 7: the newest backup is three days old"
fresh stopped; OLD="$(date -u -d '3 days ago' +%F)"; offer "$OLD"
rc="$(run env)"
[ "$rc" = 1 ] && says "stale:" && [ "$(restored)" = "$OLD" ] && [ "$(metric authentik_standby_last_ok_run_timestamp_seconds)" = 0 ] && ok "exit 1, restores what exists, the run does not count as ok" || bad "rc=$rc restored=$(restored); $(tail -n 2 "$C/out")"

echo "case 8: LATEST is malformed"
fresh stopped; echo "<Error>AccessDenied</Error>" > "$C/s3/backups/LATEST"
rc="$(run env)"
[ "$rc" = 1 ] && says "LATEST is malformed" && ! dropped && ok "exit 1, nothing dropped" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 9: a backup written by another Authentik version"
fresh stopped; OFFER_VERSION=2025.2.1 offer "$TODAY"
rc="$(run env)"
[ "$rc" = 1 ] && says "skew:" && ! dropped && ! grep -q "authentik.dump" "$C/docker.log" && [ "$(metric authentik_standby_valid)" = 1 ] && ok "exit 1 before any download or drop, and the copy here still counts" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 10: AWS has not backed up the cutover copy yet"
fresh stopped; OFFER_COPY=20251231T120000Z offer "$TODAY"
rc="$(run env)"
[ "$rc" = 0 ] && says "waiting:" && ! dropped && [ "$(metric authentik_standby_valid)" = 1 ] && ok "exit 0, a backup of an earlier copy is not restored, the cutover copy counts as valid" || bad "rc=$rc; $(tail -n 2 "$C/out")"
echo "20260101T000000Z $(( $(date -u +%s) - 50 * 3600 ))" > "$STANDBY_STATE_DIR/armed"
rc="$(run env)"
[ "$rc" = 1 ] && says "stale: AWS has written no backup of the cutover copy" && ! dropped && ok "exit 1 when that lasts 40 hours" || bad "rc=$rc; $(tail -n 2 "$C/out")"
OFFER_COPY=20260101T000000Z offer "$TODAY"
rc="$(run env)"
[ "$rc" = 0 ] && dropped && [ "$(restored)" = "$TODAY" ] && ok "a backup of the cutover copy is restored" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 11: the server starts while the dump downloads"
fresh stopped; offer "$TODAY"
rc="$(run env START_DURING_DOWNLOAD=1)"
[ "$rc" = 0 ] && says "started during this run" && ! dropped && [ ! -e "$STANDBY_STATE_DIR/RESTORING" ] && [ "$(metric authentik_standby_serving)" = 1 ] && ok "exit 0, nothing dropped, no RESTORING, metric says serving" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 12: a LATEST with no copy line"
fresh stopped; offer "$TODAY"; sed -i '/^copy=/d' "$C/s3/backups/LATEST"
rc="$(run env)"
[ "$rc" = 1 ] && says "no copy= stamp" && ! dropped && ok "exit 1, nothing dropped" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 13: 119 is stopped but nobody armed it"
fresh stopped; offer "$TODAY"; rm "$STANDBY_STATE_DIR/armed"
rc="$(run env)"
[ "$rc" = 0 ] && says "disarmed:" && ! dropped && ! grep -q "^run " "$C/docker.log" && [ "$(metric authentik_standby_armed)" = 0 ] && [ "$(metric authentik_standby_valid)" = 0 ] && ok "exit 0, no download, nothing dropped, metric says not armed" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 14: another run holds the lock"
fresh stopped; offer "$TODAY"
( exec 8> "$STANDBY_LOCK"; flock 8; sleep 4 ) &
sleep 0.5
rc="$(set +e; env PATH="$FAKE:$PATH" bash -c 'sed "s/flock -w 900 9/flock -w 1 9/" "$0" > "$C/sb.sh"; bash "$C/sb.sh"' "$SB" > "$C/out" 2>&1; echo $?)"
wait
[ "$rc" = 1 ] && says "could not take" && ! dropped && ok "exit 1 with a reason, nothing dropped" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 15: a restore dies halfway, then AWS cannot be reached"
fresh stopped; offer "$TODAY"
rc="$(run env)"
NEXT="$(date -u -d tomorrow +%F)"; offer "$NEXT"
rc="$(run env FAIL_RESTORE=1)"
rm -rf "$C/s3/backups"; : > "$C/docker.log"
rc="$(run env)"
[ "$rc" = 1 ] && says "restore-local" && [ -e "$STANDBY_STATE_DIR/RESTORING" ] && ok "exit 1 with RESTORING left, and the run names restore-local" || bad "rc=$rc; $(tail -n 2 "$C/out")"
: > "$C/docker.log"
rc="$(set +e; env PATH="$FAKE:$PATH" bash "$SB" restore-local > "$C/out" 2>&1; echo $?)"
[ "$rc" = 0 ] && dropped && ! grep -q "^run " "$C/docker.log" && [ ! -e "$STANDBY_STATE_DIR/RESTORING" ] && [ "$(restored)" = "$TODAY" ] && [ "$(metric authentik_standby_valid)" = 1 ] \
  && ok "restore-local restores the kept dump with no call to AWS, and clears RESTORING" || bad "rc=$rc restored=$(restored); log: $(cat "$C/docker.log" | cut -c1-60 | tr "\n" ";"); $(ls "$STANDBY_STATE_DIR" | tr "\n" " ")"
echo "tampered" > "$STANDBY_STATE_DIR/last.dump"; touch "$STANDBY_STATE_DIR/RESTORING"; : > "$C/docker.log"
rc="$(set +e; env PATH="$FAKE:$PATH" bash "$SB" restore-local > "$C/out" 2>&1; echo $?)"
[ "$rc" = 1 ] && says "does not match the digest" && ! dropped && ok "restore-local refuses a kept dump whose digest differs" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 16: restore-local on a guest that serves, or that nobody armed"
fresh serving
rc="$(set +e; env PATH="$FAKE:$PATH" bash "$SB" restore-local > "$C/out" 2>&1; echo $?)"
[ "$rc" = 0 ] && says "serving:" && ! dropped && ok "a serving guest is left alone" || bad "rc=$rc; $(tail -n 2 "$C/out")"
fresh stopped; rm "$STANDBY_STATE_DIR/armed"
rc="$(set +e; env PATH="$FAKE:$PATH" bash "$SB" restore-local > "$C/out" 2>&1; echo $?)"
[ "$rc" = 0 ] && says "disarmed:" && ! dropped && ok "a disarmed guest is left alone" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 17: a command dies with no report of its own"
# A day that passes the format check and that `date` rejects ends the run inside an expression.
fresh stopped; offer "$TODAY"; sed -i "1s/^$TODAY/2026-13-45/" "$C/s3/backups/LATEST"
rc="$(run env)"
[ "$rc" != 0 ] && ! dropped && grep -q "died before it reported" "$STANDBY_STATE_DIR/state" && [ "$(metric authentik_standby_last_ok_run_timestamp_seconds)" = 0 ] && ok "exit $rc, and the state file and metrics still record the failed run" || bad "rc=$rc; state: $(cat "$STANDBY_STATE_DIR/state" 2>/dev/null | tr '\n' ' '); $(tail -n 2 "$C/out")"

echo "case 20: restore-local on a healthy standby"
fresh stopped; offer "$TODAY"; rc="$(run env)"; : > "$C/docker.log"
rc="$(set +e; env PATH="$FAKE:$PATH" bash "$SB" restore-local > "$C/out" 2>&1; echo $?)"
[ "$rc" = 1 ] && says "no RESTORING marker" && ! dropped && ok "exit 1, nothing dropped" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 21: the server's media cannot be found"
fresh stopped; offer "$TODAY"
rc="$(run env NO_MEDIA_MOUNT=1)"
[ "$rc" = 1 ] && says "no /media mount" && ! dropped && [ -f "$MEDIA_VOL/old.png" ] && [ ! -e "$STANDBY_STATE_DIR/RESTORING" ] && ok "no /media mount: exit 1 before the drop, media untouched" || bad "rc=$rc; $(tail -n 2 "$C/out")"
fresh stopped; offer "$TODAY"
rc="$(run env NO_SERVER_CONTAINER=1)"
[ "$rc" = 1 ] && says "no server container" && ! dropped && ok "no server container: exit 1 before the drop" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 18: armed again, but this guest served after the backup AWS offers was taken"
fresh stopped; offer "$TODAY"; echo "$(( $(date -u +%s) + 600 ))" > "$STANDBY_STATE_DIR/served-at"
rc="$(run env)"
[ "$rc" = 1 ] && says "refused: this guest served" && ! dropped && ok "exit 1, nothing dropped" || bad "rc=$rc; $(tail -n 2 "$C/out")"
echo "$(( $(date -u +%s) - 600 ))" > "$STANDBY_STATE_DIR/served-at"
rc="$(run env)"
[ "$rc" = 0 ] && dropped && [ "$(restored)" = "$TODAY" ] && ok "a backup taken after the guest last served is restored" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 19: a second arming keeps the dump the first arming made"
fresh stopped; offer "$TODAY"; rc="$(run env)"
echo "20260101T000000Z $(( $(date -u +%s) - 60 ))" > "$STANDBY_STATE_DIR/armed"; rm -f "$STANDBY_STATE_DIR/restored"
rc="$(run env)"
[ "$rc" = 0 ] && [ "$(ls "$STANDBY_STATE_DIR"/pre-standby-*.dump | wc -l)" = 2 ] && ok "two pre-standby dumps are present after two armings" || bad "rc=$rc; $(ls "$STANDBY_STATE_DIR")"

echo "test-authentik-standby: $PASS passed, $FAIL failed, across 21 cases."
[ "$FAIL" -eq 0 ] && [ "$PASS" -eq 33 ] || { echo "FAIL: expected 33 checks to pass."; exit 1; }
