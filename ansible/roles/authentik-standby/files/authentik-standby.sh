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
#   authentik-standby.sh restore-local   restore the last dump this guest restored, kept on its
#                                 own disk. For a half-done restore while AWS cannot be reached.
#
# Safe by default:
#   - It restores only while `armed` exists. scripts/seed-authentik-aws.sh --final writes that
#     file once the cutover copy is proven, and every start of 119 from the Mac scripts removes
#     it. So a 119 that serves, or that is stopped for maintenance while it is the serving
#     copy, is never a restore target. Before the cutover the run reports `disarmed`.
#   - `armed` names the cutover copy. LATEST names the copy the AWS database descends from
#     (copy=). A backup of an earlier copy, such as a rehearsal, is older than the database 119
#     holds, so the run keeps that database and waits.
#   - It never restores while 119's server or worker runs, and it reads that state again just
#     before it drops the database. One lock, /run/authentik-standby.lock, covers the whole
#     run, and the Mac scripts that stop or start 119 take the same lock.
#   - `served-at` records that a start made this guest a live copy. A backup taken before that
#     time is older than what this guest wrote, so it is never restored, armed or not.
#   - A guest that runs while it is armed is a drill, or a mistake. The run reports it, and an
#     alert fires when it lasts.
#   - A backup written by another Authentik version is not restored: an older server must not
#     open a newer database. The run fails and 119 keeps the copy it holds.
#   - RESTORING marks a restore in flight. A run that dies halfway leaves it, the state reads
#     `invalid`, and scripts/seed-authentik-aws.sh --start-lab refuses to start that database.
#   - The first restore after each arming keeps the database 119 held as pre-standby-*.dump.
#   - Each good restore keeps its verified dump and media as last.dump and last-media.tar.gz,
#     so `restore-local` can finish a half-done restore with no route to AWS. Each arming
#     removes them, so the kept dump is never from before the copy this guest is armed for.
#   - Every failure exits non-zero and says what it read, and a run that dies anywhere still
#     writes its state. The metrics file says when the last good run was, so an alert fires on
#     a standby that stopped checking.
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
LOCK="${STANDBY_LOCK:-/run/authentik-standby.lock}"
APP_UID="${APP_UID:-1000}"
install -d -m 0700 "$S" "$S/dl"
log() { echo "authentik-standby: $*"; }
dc() { docker compose --project-directory "$D" -f "$D/docker-compose.yml" "$@"; }

MODE="${1:-run}"
case "$MODE" in run|status|restore-local) : ;; *) echo "authentik-standby: unknown mode '$MODE'. Use no argument, status or restore-local."; exit 2 ;; esac
if [ "$MODE" = status ]; then
  [ -s "$S/state" ] && cat "$S/state" || echo "state=never-ran"
  [ -s "$S/armed" ] && echo "armed=$(cut -d' ' -f1 "$S/armed")" || echo "armed=no"
  [ ! -s "$S/served-at" ] || echo "served_at=$(head -n 1 "$S/served-at" | tr -cd '0-9')"
  [ ! -e "$S/RESTORING" ] || { echo "RESTORING is present: a restore did not finish, so this database must not serve."; exit 1; }
  exit 0
fi

# state: standby (armed, holding a proven copy, stopped), serving (119 is live), disarmed (119
# is stopped but is not a standby), invalid (a restore is half done).
report() { # $1 state, $2 detail, $3 ok run (1) or failed run (0)
  local now valid=0 serving=0 armed=0 day_ts=0 day
  REPORTED=1
  now="$(date -u +%s)"
  day="$(awk '{print $1}' "$S/restored" 2>/dev/null || true)"
  [ -z "$day" ] || day_ts="$(date -u -d "$day" +%s 2>/dev/null || echo 0)"
  # Before the first restore, the copy here is the cutover database, as old as the arming.
  [ "$day_ts" != 0 ] || day_ts="$(cut -d' ' -f2 "$S/armed" 2>/dev/null || echo 0)"
  [ "$1" = standby ] && valid=1
  [ "$1" = serving ] && serving=1
  [ -s "$S/armed" ] && armed=1
  printf 'state=%s\ndetail=%s\nchecked_at=%s\nrestored=%s\n' "$1" "$2" "$(date -u +%FT%TZ)" "$(cat "$S/restored" 2>/dev/null || true)" > "$S/state"
  [ "$3" = 1 ] && echo "$now" > "$S/last-ok"
  if [ -d "$TEXTFILE_DIR" ]; then
    {
      echo "# HELP authentik_standby_valid 1 when LXC 119 is armed, stopped and holds a proven copy."
      echo "# TYPE authentik_standby_valid gauge"
      echo "authentik_standby_valid $valid"
      echo "# HELP authentik_standby_serving 1 when LXC 119's server or worker runs, so no restore happens."
      echo "# TYPE authentik_standby_serving gauge"
      echo "authentik_standby_serving $serving"
      echo "# HELP authentik_standby_armed 1 when LXC 119 is the standby of a proven cutover and may restore."
      echo "# TYPE authentik_standby_armed gauge"
      echo "authentik_standby_armed $armed"
      echo "# HELP authentik_standby_backup_day_timestamp_seconds Midnight UTC of the backup day the copy here is from, or the cutover time before the first restore."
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
# A failed run. The database here still counts while it is armed and no restore is half done.
fail() { log "$1"; report "$( [ -s "$S/armed" ] && [ ! -e "$S/RESTORING" ] && echo standby || echo invalid )" "$1" 0; exit 1; }
serving() { local r; r="$(dc ps --status running --services)" || fail "could not read the compose stack in $D"; grep -Eq '^(server|worker)$' <<<"$r"; }

exec 9> "$LOCK"
flock -w 900 9 || fail "could not take $LOCK in 15 minutes: another run, or a Mac script, holds it"
# A command that fails outside a `|| fail` ends the run under `set -e`. Report then too, so the
# state file and the metrics never keep the previous run's "valid" over a restore that died.
REPORTED=0
on_exit() {
  local rc=$?
  if [ "$rc" -ne 0 ] && [ "$REPORTED" -eq 0 ]; then
    log "the run ended with exit $rc before it reported its state"
    report "$( [ -s "$S/armed" ] && [ ! -e "$S/RESTORING" ] && echo standby || echo invalid )" "the run died before it reported (exit $rc)" 0 || true
  fi
  exit "$rc"
}
trap on_exit EXIT

# ── 1. Never touch a database that serves, or that nobody armed ────────────────────────────────
if serving; then
  log "serving: the server or worker runs here, so this database is live. Nothing was restored."
  report serving "server or worker running" 1
  exit 0
fi
if [ ! -s "$S/armed" ]; then
  log "disarmed: no proven cutover made this guest a standby, or it was started since. Nothing was restored."
  report disarmed "not armed" 1
  exit 0
fi
read -r armed_copy armed_at < "$S/armed"
grep -Eq '^[0-9]{8}T[0-9]{6}Z [0-9]+$' <<<"$armed_copy $armed_at" || fail "$S/armed is malformed"
# Replace this guest's database and media with one verified dump. $1 dump, $2 media, $3 label.
restore_from() {
  local pgver tables users sid media
  # Where the server keeps its media. 119 mounts a named Docker volume at /media, and a bind
  # mount of $D/media is the other layout, so ask the server container itself. Read before
  # anything is dropped, so a guest whose media cannot be found keeps the copy it holds.
  sid="$(dc ps -aq server | head -n 1)" || fail "could not read the server container in $D"
  [ -n "$sid" ] || fail "no server container exists in $D, so where its media lives is unknown. Nothing was restored."
  media="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/media"}}{{.Source}}{{end}}{{end}}' "$sid")" || fail "could not inspect the server container"
  case "$media" in /?*) : ;; *) fail "the server container has no /media mount (read '$media'). Nothing was restored." ;; esac
  [ -d "$media" ] || fail "the server's media directory $media does not exist. Nothing was restored."
  dc up -d --wait postgresql || fail "Postgres on this guest did not start"
  pgver="$(dc exec -T postgresql sh -c 'psql -U "$POSTGRES_USER" -d postgres -tAc "show server_version_num"' | tr -d '[:space:]')" || fail "could not read this guest's Postgres version"
  case "$pgver" in ''|*[!0-9]*) fail "could not read this guest's Postgres version" ;; esac
  [ "$pgver" -ge 160000 ] || fail "this guest runs Postgres $pgver. The AWS host dumps from 16, which an older server cannot restore. Upgrade Postgres here first."
  # Read the server's state again. The download took time, and this is the last moment before the drop.
  if serving; then
    log "serving: the server or worker started during this run. Nothing was dropped."
    rm -f "$S/dl/"*
    report serving "server or worker started during the run" 1
    exit 0
  fi
  # Keyed by the arming, so each arming keeps the database this guest held before its first restore.
  if [ ! -s "$S/pre-standby-$armed_copy-$armed_at.dump" ] && [ ! -e "$S/RESTORING" ]; then
    dc exec -T postgresql sh -c 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$S/pre-standby.dump.new" || fail "could not keep the database this guest held as a dump"
    [ "$(stat -c %s "$S/pre-standby.dump.new")" -gt 100000 ] || fail "the database this guest held dumped to under 100 kB, so nothing was replaced"
    # Keep the newest earlier one as well, so a second arming never deletes the only copy of
    # what the first arming replaced.
    { ls -1t "$S"/pre-standby-*.dump 2>/dev/null || true; } | tail -n +2 | while IFS= read -r old; do rm -f "$old"; done
    mv "$S/pre-standby.dump.new" "$S/pre-standby-$armed_copy-$armed_at.dump"
    log "kept the database this guest held as $S/pre-standby-$armed_copy-$armed_at.dump"
  fi
  touch "$S/RESTORING"
  rm -f "$S/restored"
  dc exec -T postgresql sh -c 'dropdb -U "$POSTGRES_USER" --if-exists --force "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" -O "$POSTGRES_USER" "$POSTGRES_DB"' || fail "could not recreate the database"
  dc exec -T postgresql sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --role="$POSTGRES_USER" --exit-on-error' < "$1" || fail "pg_restore of the $3 dump failed"
  tables="$(dc exec -T postgresql sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "select count(*) from information_schema.tables where table_schema = '"'"'public'"'"'"' | tr -d '[:space:]')" || fail "could not count the restored tables"
  users="$(dc exec -T postgresql sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "select count(*) from authentik_core_user"' | tr -d '[:space:]')" || fail "could not count the restored users"
  [ "${tables:-0}" -gt 50 ] && [ "${users:-0}" -gt 0 ] || fail "the restore left ${tables:-0} tables and ${users:-0} users, which is not an Authentik database"
  rm -rf "$S/media.new"
  install -d -m 0755 "$S/media.new"
  (umask 022 && tar -xzf "$2" -C "$S/media.new" --no-same-owner) || fail "could not unpack the $3 media"
  chown -R "$APP_UID:$APP_UID" "$S/media.new" || fail "could not set the owner of the $3 media"
  # Replace the contents and keep the directory: it may be a volume's own data directory. A
  # death in here leaves RESTORING, so the next run does the whole restore again.
  find "$media" -mindepth 1 -maxdepth 1 -exec rm -rf {} + || fail "could not clear the old media in $media"
  cp -a "$S/media.new/." "$media/" || fail "could not put the $3 media in $media"
  rm -rf "$S/media.new"
  log "restored the $3 backup: $tables tables, $users users, media in $media"
}

# ── 1b. Finish a half-done restore from this guest's own disk ─────────────────────────────────
if [ "$MODE" = restore-local ]; then
  # Only for a restore that died. A healthy standby holds a copy at least as new as the kept dump.
  [ -e "$S/RESTORING" ] || fail "restore-local finishes a half-done restore, and no RESTORING marker is present. Nothing was restored."
  [ -s "$S/last.line" ] && [ -s "$S/last.dump" ] && [ -s "$S/last-media.tar.gz" ] || fail "no local copy: $S/last.dump, last-media.tar.gz and last.line are not all present. The hand recovery is in docs/runbooks/authentik-aws.md."
  last="$(head -n 1 "$S/last.line")"
  grep -Eq '^20[0-9]{2}-[0-9]{2}-[0-9]{2} [0-9a-f]{64} [0-9a-f]{64} [0-9]+$' <<<"$last" || fail "$S/last.line is malformed"
  read -r day dsha msha _ <<<"$last"
  [ "$(sha256sum "$S/last.dump" | cut -d' ' -f1)" = "$dsha" ] || fail "$S/last.dump does not match the digest in last.line"
  [ "$(sha256sum "$S/last-media.tar.gz" | cut -d' ' -f1)" = "$msha" ] || fail "$S/last-media.tar.gz does not match the digest in last.line"
  log "restoring the $day backup from this guest's own disk"
  restore_from "$S/last.dump" "$S/last-media.tar.gz" "$day"
  echo "$last" > "$S/restored"
  rm -f "$S/RESTORING"
  report standby "holds the $day backup, restored from the local copy" 1
  log "ok: standby holds the $day backup again. It may be behind AWS; the next timer run checks."
  exit 0
fi
[ ! -e "$S/RESTORING" ] || log "an earlier restore did not finish. This run restores again."

# ── 2. What does AWS offer ─────────────────────────────────────────────────────────────────────
[ -s "$KEYS" ] || fail "$KEYS is missing. Pedro runs scripts/seed-authentik-standby.sh."
awsc() { docker run --rm --env-file "$KEYS" -e AWS_DEFAULT_REGION="$AWS_REGION" -v "$S/dl:/dl" "$AWS_CLI_IMAGE" "$@"; }
rm -f "$S/dl/"*
awsc s3 cp "s3://$BUCKET/backups/LATEST" /dl/LATEST --only-show-errors || fail "could not read s3://$BUCKET/backups/LATEST. To finish a half-done restore without AWS, run: authentik-standby.sh restore-local"
latest="$(head -n 1 "$S/dl/LATEST")"
grep -Eq '^20[0-9]{2}-[0-9]{2}-[0-9]{2} [0-9a-f]{64} [0-9a-f]{64} [0-9]+$' <<<"$latest" || fail "backups/LATEST is malformed: '${latest:0:60}'"
read -r day dsha msha dsize <<<"$latest"
field() { sed -n "s/^$1=//p" "$S/dl/LATEST" | head -n 1 | tr -d '[:space:]'; }
their_copy="$(field copy)"; their_ver="$(field version)"; their_taken="$(field taken)"
if [ -s "$S/served-at" ]; then
  served_at="$(head -n 1 "$S/served-at" | tr -cd '0-9')"
  case "$their_taken" in ''|*[!0-9]*) their_taken=0 ;; esac
  if [ -z "$served_at" ] || [ "$their_taken" -lt "$served_at" ]; then
    rm -f "$S/dl/"*
    fail "refused: this guest served as a live copy at ${served_at:-an unreadable time}, after the backup AWS offers was taken ($their_taken). That backup is older than this database. Nothing was restored. Read \"The markers on 119\" in docs/runbooks/authentik-aws.md."
  fi
fi
grep -Eq '^[0-9]{8}T[0-9]{6}Z$' <<<"$their_copy" || fail "backups/LATEST names no copy= stamp, so its place against the cutover is unknown. Apply environments/authentik from main."
our_ver="$(sed -n 's#^[[:space:]]*image:[[:space:]]*ghcr\.io/goauthentik/server:##p' "$D/docker-compose.yml" | head -n 1 | tr -d '[:space:]')"
age_h=$(( ( $(date -u +%s) - $(date -u -d "$day" +%s) ) / 3600 ))
log "LATEST names the $day backup of copy $their_copy ($dsize bytes, $age_h hours after that day began)"

# The stamps are UTC times in one fixed format, so string order is time order.
if [[ "$their_copy" < "$armed_copy" ]] && [ ! -e "$S/RESTORING" ]; then
  # AWS has not yet backed up the cutover copy. What it offers descends from an earlier copy,
  # so it is older than the database here.
  rm -f "$S/dl/"*
  log "waiting: the newest AWS backup is of copy $their_copy, older than the cutover copy $armed_copy that this guest holds."
  if [ $(( $(date -u +%s) - armed_at )) -gt $(( MAX_BACKUP_AGE_HOURS * 3600 )) ]; then
    log "stale: AWS has written no backup of the cutover copy in $MAX_BACKUP_AGE_HOURS hours. Check authentik-backup.timer on the AWS host."
    report standby "no AWS backup of the cutover copy" 0
    exit 1
  fi
  report standby "holds the cutover copy; AWS has not backed it up yet" 1
  exit 0
fi

# ── 3. Can this guest's Authentik open it ─────────────────────────────────────────────────────
# Checked before anything is dropped, so a skew leaves the copy here as it is.
if [ -z "$their_ver" ] || [ -z "$our_ver" ] || [ "$their_ver" != "$our_ver" ]; then
  rm -f "$S/dl/"*
  fail "skew: the backup was written by Authentik '${their_ver:-unknown}', and this guest runs '${our_ver:-unknown}'. Nothing was restored. Set both to one version (authentik_version in environments/authentik and authentik_standby_version in roles/authentik-standby)."
fi

if [ "$latest" != "$(cat "$S/restored" 2>/dev/null || true)" ] || [ -e "$S/RESTORING" ]; then
  # ── 4. Download, verify, restore ─────────────────────────────────────────────────────────────
  awsc s3 cp "s3://$BUCKET/backups/$day/authentik.dump" /dl/authentik.dump --only-show-errors || fail "could not download the $day dump"
  awsc s3 cp "s3://$BUCKET/backups/$day/media.tar.gz" /dl/media.tar.gz --only-show-errors || fail "could not download the $day media"
  [ "$(sha256sum "$S/dl/authentik.dump" | cut -d' ' -f1)" = "$dsha" ] || fail "the $day dump does not match the digest in LATEST"
  [ "$(sha256sum "$S/dl/media.tar.gz" | cut -d' ' -f1)" = "$msha" ] || fail "the $day media does not match the digest in LATEST"
  restore_from "$S/dl/authentik.dump" "$S/dl/media.tar.gz" "$day"
  # Keep the verified pair on this guest's disk, for `restore-local`. The digests in last.line
  # guard a pair that is half moved.
  mv "$S/dl/authentik.dump" "$S/last.dump" || fail "could not keep the $day dump as the local copy"
  mv "$S/dl/media.tar.gz" "$S/last-media.tar.gz" || fail "could not keep the $day media as the local copy"
  echo "$latest" > "$S/last.line"
  echo "$latest" > "$S/restored"
  rm -f "$S/RESTORING" "$S/dl/"*
else
  rm -f "$S/dl/"*
  log "the $day backup is already restored here"
fi

# ── 5. Is it fresh enough ─────────────────────────────────────────────────────────────────────
if [ "$age_h" -gt "$MAX_BACKUP_AGE_HOURS" ]; then
  log "stale: the newest backup AWS offers is from $day, more than $MAX_BACKUP_AGE_HOURS hours ago. Check authentik-backup.timer on the AWS host."
  report standby "newest backup is from $day" 0
  exit 1
fi
report standby "holds the $day backup" 1
log "ok: standby holds the $day backup, server and worker stopped"
