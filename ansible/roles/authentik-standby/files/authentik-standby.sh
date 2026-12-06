#!/bin/bash
# authentik-standby.sh — keep LXC 119 a restorable copy of the Authentik that serves from AWS.
#
# A systemd timer runs this every six hours inside LXC 119. It reads backups/LATEST in the AWS
# host's bucket, which names the nightly dump by digest, and restores that dump into 119's own
# Postgres while 119's server and worker stay stopped. So every night proves that the backup
# restores, and 119 holds a copy outside AWS that is at most a day old. The rollback is to start
# the server and worker here and point auth.pdlab.dev at the lab (docs/runbooks/authentik-aws.md).
#
#   authentik-standby.sh          one run: check, and restore when LATEST names a newer dump
#   authentik-standby.sh status   print the state file; exit 1 when a restore is half done
#
# Safe by default:
#   - It never restores while 119's server or worker runs. A running server means 119 is serving,
#     and its database is the live one. The run reports `serving` and changes nothing.
#   - RESTORING marks a restore in flight. A run that dies halfway leaves it, the state reads
#     `invalid`, and scripts/seed-authentik-aws.sh --start-lab refuses to start that database.
#   - A copy written by another Authentik version reads as `skew`, and --start-lab refuses it:
#     an older server must not open a newer database. Bring 119's image tag to the AWS version.
#   - One lock, /run/authentik-standby.lock, covers the whole run. The Mac scripts that stop or
#     start 119 take the same lock, and the run reads the server's state again just before it
#     drops the database, so a start and a restore never overlap.
#   - not-before holds the time of the cutover copy. A backup taken before it is older than the
#     database 119 already holds, so the run keeps that database and waits for a later backup.
#   - The first restore keeps the database 119 held at the cutover as pre-standby.dump.
#   - Every failure exits non-zero and says what it read. The metrics file says when the last
#     good run was, so an alert fires on a standby that stopped checking.
set -euo pipefail
umask 077

CONF="${STANDBY_CONF:-/etc/authentik-standby/standby.conf}"
[ -r "$CONF" ] || { echo "authentik-standby: $CONF is missing. Run services/configure-authentik-standby.yml."; exit 1; }
# shellcheck disable=SC1090
. "$CONF"
: "${BUCKET:?}" "${AWS_REGION:?}" "${AWS_CLI_IMAGE:?}" "${MAX_BACKUP_AGE_HOURS:?}"
D="${AUTHENTIK_DIR:-/opt/authentik}"
S="${STANDBY_STATE_DIR:-/var/lib/authentik-standby}"
KEYS="${STANDBY_KEYS:-/etc/authentik-standby/aws.env}"
TEXTFILE_DIR="${TEXTFILE_DIR:-/var/lib/prometheus/node-exporter}"
APP_UID="${APP_UID:-1000}"
install -d -m 0700 "$S" "$S/dl"
log() { echo "authentik-standby: $*"; }
dc() { docker compose --project-directory "$D" -f "$D/docker-compose.yml" "$@"; }

LOCK="${STANDBY_LOCK:-/run/authentik-standby.lock}"
if [ "${1:-run}" != status ] && [ "${STANDBY_LOCKED:-}" != 1 ]; then
  # Wait up to 15 minutes for a Mac script that holds the lock, then run under it.
  STANDBY_LOCKED=1 exec flock -w 900 "$LOCK" "$0" "$@"
fi

if [ "${1:-run}" = status ]; then
  [ -s "$S/state" ] && cat "$S/state" || echo "state=never-ran"
  [ ! -e "$S/RESTORING" ] || { echo "RESTORING is present: a restore did not finish, so this database must not serve."; exit 1; }
  ! grep -q '^state=skew$' "$S/state" 2>/dev/null || { echo "The copy comes from another Authentik version, so this server must not open it. Set the image tag in $D/docker-compose.yml to that version, pull, and run the restore again."; exit 1; }
  exit 0
fi

# state: standby (a proven copy, stopped), serving (119 is live), invalid (no proven copy),
# skew (a proven copy that this guest's Authentik version must not open).
# backup_day_ts is midnight UTC of the day LATEST names, 0 when unknown.
report() { # $1 state, $2 detail, $3 ok run (1) or failed run (0)
  local now valid=0 serving=0 day_ts=0 day
  now="$(date -u +%s)"
  day="$(awk '{print $1}' "$S/restored" 2>/dev/null || true)"
  [ -z "$day" ] || day_ts="$(date -u -d "$day" +%s 2>/dev/null || echo 0)"
  # Before the first restore, the copy here is the cutover database, as old as not-before.
  [ "$day_ts" != 0 ] || day_ts="$(cat "$S/not-before" 2>/dev/null || echo 0)"
  [ "$1" = standby ] && valid=1
  [ "$1" = serving ] && serving=1
  printf 'state=%s\ndetail=%s\nchecked_at=%s\nrestored=%s\n' "$1" "$2" "$(date -u +%FT%TZ)" "$(cat "$S/restored" 2>/dev/null || true)" > "$S/state"
  [ "$3" = 1 ] && echo "$now" > "$S/last-ok"
  if [ -d "$TEXTFILE_DIR" ]; then
    {
      echo "# HELP authentik_standby_valid 1 when LXC 119 holds a proven restored copy and is stopped."
      echo "# TYPE authentik_standby_valid gauge"
      echo "authentik_standby_valid $valid"
      echo "# HELP authentik_standby_serving 1 when LXC 119's server or worker runs, so no restore happens."
      echo "# TYPE authentik_standby_serving gauge"
      echo "authentik_standby_serving $serving"
      echo "# HELP authentik_standby_backup_day_timestamp_seconds Midnight UTC of the backup day the restored copy is from."
      echo "# TYPE authentik_standby_backup_day_timestamp_seconds gauge"
      echo "authentik_standby_backup_day_timestamp_seconds $day_ts"
      echo "# HELP authentik_standby_last_ok_run_timestamp_seconds When the last run finished without an error."
      echo "# TYPE authentik_standby_last_ok_run_timestamp_seconds gauge"
      echo "authentik_standby_last_ok_run_timestamp_seconds $(cat "$S/last-ok" 2>/dev/null || echo 0)"
    } > "$TEXTFILE_DIR/authentik_standby.prom.$$"
    chmod 0644 "$TEXTFILE_DIR/authentik_standby.prom.$$"
    mv "$TEXTFILE_DIR/authentik_standby.prom.$$" "$TEXTFILE_DIR/authentik_standby.prom"
  else
    log "no $TEXTFILE_DIR, so no metrics were written. Install the node exporter on this guest."
  fi
}
# Without a restore, the database here still counts when it is the cutover copy (not-before).
fail() { log "$1"; report "$( { [ -s "$S/restored" ] || [ -s "$S/not-before" ]; } && [ ! -e "$S/RESTORING" ] && echo standby || echo invalid )" "$1" 0; exit 1; }
serving() { local r; r="$(dc ps --status running --services)" || fail "could not read the compose stack in $D"; grep -Eq '^(server|worker)$' <<<"$r"; }

# ── 1. Never touch a database that serves ──────────────────────────────────────────────────────
if serving; then
  log "serving: the server or worker runs here, so this database is live. Nothing was restored."
  report serving "server or worker running" 1
  exit 0
fi
[ ! -e "$S/RESTORING" ] || log "an earlier restore did not finish. This run restores again."

# ── 2. What does AWS offer ─────────────────────────────────────────────────────────────────────
[ -s "$KEYS" ] || fail "$KEYS is missing. Pedro runs scripts/seed-authentik-standby.sh."
awsc() { docker run --rm --env-file "$KEYS" -e AWS_DEFAULT_REGION="$AWS_REGION" -v "$S/dl:/dl" "$AWS_CLI_IMAGE" "$@"; }
rm -f "$S/dl/"*
awsc s3 cp "s3://$BUCKET/backups/LATEST" /dl/LATEST --only-show-errors || fail "could not read s3://$BUCKET/backups/LATEST"
latest="$(head -n 1 "$S/dl/LATEST")"
grep -Eq '^20[0-9]{2}-[0-9]{2}-[0-9]{2} [0-9a-f]{64} [0-9a-f]{64} [0-9]+$' <<<"$latest" || fail "backups/LATEST is malformed: '${latest:0:60}'"
read -r day dsha msha dsize <<<"$latest"
their_ver="$(sed -n 's/^version=//p' "$S/dl/LATEST" | head -n 1 | tr -d '[:space:]')"
taken="$(sed -n 's/^taken=//p' "$S/dl/LATEST" | head -n 1 | tr -d '[:space:]')"
case "$taken" in ''|*[!0-9]*) fail "backups/LATEST carries no taken= line, so its age against the cutover is unknown. Apply environments/authentik from main." ;; esac
our_ver="$(sed -n 's#^[[:space:]]*image:[[:space:]]*ghcr\.io/goauthentik/server:##p' "$D/docker-compose.yml" | head -n 1 | tr -d '[:space:]')"
age_h=$(( ( $(date -u +%s) - $(date -u -d "$day" +%s) ) / 3600 ))
log "LATEST names the $day backup ($dsize bytes, $age_h hours after that day began)"

not_before="$(cat "$S/not-before" 2>/dev/null || echo 0)"
case "$not_before" in ''|*[!0-9]*) fail "$S/not-before is malformed" ;; esac
if [ "$taken" -le "$not_before" ] && [ ! -e "$S/RESTORING" ]; then
  # The database here came from 119 itself at the cutover, or from a later restore. Either is
  # newer than this backup, so restoring it would move the standby backward.
  log "waiting: the newest AWS backup ($day) was taken before the cutover copy, so this guest keeps the newer database it holds."
  rm -f "$S/dl/"*
  if [ $(( $(date -u +%s) - not_before )) -gt $(( MAX_BACKUP_AGE_HOURS * 3600 )) ]; then
    log "stale: AWS has written no backup in the $MAX_BACKUP_AGE_HOURS hours since the cutover copy. Check authentik-backup.timer on the AWS host."
    report standby "no AWS backup since the cutover copy" 0
    exit 1
  fi
  report standby "holds the cutover copy; no AWS backup since" 1
  exit 0
fi

if [ "$latest" != "$(cat "$S/restored" 2>/dev/null || true)" ] || [ -e "$S/RESTORING" ]; then
  # ── 3. Download, verify, restore ─────────────────────────────────────────────────────────────
  awsc s3 cp "s3://$BUCKET/backups/$day/authentik.dump" /dl/authentik.dump --only-show-errors || fail "could not download the $day dump"
  awsc s3 cp "s3://$BUCKET/backups/$day/media.tar.gz" /dl/media.tar.gz --only-show-errors || fail "could not download the $day media"
  [ "$(sha256sum "$S/dl/authentik.dump" | cut -d' ' -f1)" = "$dsha" ] || fail "the $day dump does not match the digest in LATEST"
  [ "$(sha256sum "$S/dl/media.tar.gz" | cut -d' ' -f1)" = "$msha" ] || fail "the $day media does not match the digest in LATEST"
  dc up -d --wait postgresql || fail "Postgres on this guest did not start"
  pgver="$(dc exec -T postgresql sh -c 'psql -U "$POSTGRES_USER" -d postgres -tAc "show server_version_num"' | tr -d '[:space:]')"
  case "$pgver" in ''|*[!0-9]*) fail "could not read this guest's Postgres version" ;; esac
  [ "$pgver" -ge 160000 ] || fail "this guest runs Postgres $pgver. The AWS host dumps from 16, which an older server cannot restore. Upgrade Postgres here first."
  if [ ! -s "$S/pre-standby.dump" ]; then
    dc exec -T postgresql sh -c 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$S/pre-standby.dump.new" || fail "could not keep the cutover database as pre-standby.dump"
    [ "$(stat -c %s "$S/pre-standby.dump.new")" -gt 100000 ] || fail "the cutover database dumped to under 100 kB, so nothing was replaced"
    mv "$S/pre-standby.dump.new" "$S/pre-standby.dump"
    log "kept the database from the cutover as $S/pre-standby.dump"
  fi
  # Read the server's state again. The download took time, and this is the last moment before the drop.
  ! serving || fail "the server or worker started during this run, so nothing was dropped"
  touch "$S/RESTORING"
  rm -f "$S/restored"
  dc exec -T postgresql sh -c 'dropdb -U "$POSTGRES_USER" --if-exists --force "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" -O "$POSTGRES_USER" "$POSTGRES_DB"' || fail "could not recreate the database"
  dc exec -T postgresql sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --role="$POSTGRES_USER" --exit-on-error' < "$S/dl/authentik.dump" || fail "pg_restore of the $day dump failed"
  tables="$(dc exec -T postgresql sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "select count(*) from information_schema.tables where table_schema = '"'"'public'"'"'"' | tr -d '[:space:]')"
  users="$(dc exec -T postgresql sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "select count(*) from authentik_core_user"' | tr -d '[:space:]')"
  [ "${tables:-0}" -gt 50 ] && [ "${users:-0}" -gt 0 ] || fail "the restore left ${tables:-0} tables and ${users:-0} users, which is not an Authentik database"
  rm -rf "$S/media.new"
  install -d -m 0755 "$S/media.new"
  (umask 022 && tar -xzf "$S/dl/media.tar.gz" -C "$S/media.new" --no-same-owner) || fail "could not unpack the $day media"
  chown -R "$APP_UID:$APP_UID" "$S/media.new"
  rm -rf "$S/media.old"
  [ ! -d "$D/media" ] || mv "$D/media" "$S/media.old"
  mv "$S/media.new" "$D/media"
  rm -rf "$S/media.old"
  echo "$latest" > "$S/restored"
  rm -f "$S/RESTORING" "$S/dl/"*
  log "restored the $day backup: $tables tables, $users users"
else
  rm -f "$S/dl/"*
  log "the $day backup is already restored here"
fi

# ── 4. Can this guest's Authentik open it ─────────────────────────────────────────────────────
if [ -z "$their_ver" ] || [ -z "$our_ver" ] || [ "$their_ver" != "$our_ver" ]; then
  log "skew: the backup was written by Authentik '${their_ver:-unknown}', and this guest runs '${our_ver:-unknown}'. Set both to one version (authentik_version in environments/authentik and in roles/authentik)."
  report skew "backup from ${their_ver:-unknown}, guest runs ${our_ver:-unknown}" 0
  exit 1
fi

# ── 5. Is it fresh enough ─────────────────────────────────────────────────────────────────────
if [ "$age_h" -gt "$MAX_BACKUP_AGE_HOURS" ]; then
  log "stale: the newest backup AWS offers is from $day, more than $MAX_BACKUP_AGE_HOURS hours ago. Check authentik-backup.timer on the AWS host."
  report standby "newest backup is from $day" 0
  exit 1
fi
report standby "holds the $day backup" 1
log "ok: standby holds the $day backup, server and worker stopped"
