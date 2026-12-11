#!/bin/bash
# authentik-backup.sh — nightly dump of the AWS Authentik to its bucket (PET-932).
# A systemd timer runs it at 07:30 UTC. The bucket keeps backups/ for backup_retention_days.
# It backs up only a host that holds a restored copy, and every failure exits non-zero.
# The standby on LXC 119 pulls what backups/LATEST names (roles/authentik-standby).
set -euo pipefail
umask 077
: "${BUCKET:?}" "${AWS_REGION:?}"
export AWS_REGION
D=/opt/authentik
S="$D/state"
[ -s "$S/restored-stamp" ] || { echo "authentik-backup: no restored copy on this host, so there is nothing to back up."; exit 0; }
day="$(date -u +%F)"
dc() { docker compose --project-directory "$D" -f "$D/docker-compose.yml" "$@"; }

# When the dump began, in epoch seconds.
taken="$(date -u +%s)"
# Row counts, read just before the dump. They are exact when the server and worker are stopped,
# which is how scripts/authentik-return-to-lab.sh proves the copy it moves. This query must equal
# COUNT_SQL in authentik-sync.sh.
COUNT_SQL="select 'users=' || (select count(*) from authentik_core_user) || ' groups=' || (select count(*) from authentik_core_group) || ' apps=' || (select count(*) from authentik_core_application) || ' providers=' || (select count(*) from authentik_core_provider) || ' events=' || (select count(*) from authentik_events_event);"
counts="$(dc exec -T postgresql sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tA -v probe=counts' <<<"$COUNT_SQL" | tr -d '\r\n')"
grep -Eq '^users=[0-9]+ groups=[0-9]+ apps=[0-9]+ providers=[0-9]+ events=[0-9]+$' <<<"$counts" || { echo "authentik-backup: could not read the row counts (got '${counts:0:80}')."; exit 1; }
dc exec -T postgresql sh -c 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$S/backup.dump"
size="$(stat -c %s "$S/backup.dump")"
[ "$size" -gt 100000 ] || { echo "authentik-backup: the dump is $size bytes, too small for an Authentik database."; exit 1; }
aws s3 cp "$S/backup.dump" "s3://$BUCKET/backups/$day/authentik.dump" --only-show-errors
tar -czf "$S/backup-media.tar.gz" -C "$D/media" .
aws s3 cp "$S/backup-media.tar.gz" "s3://$BUCKET/backups/$day/media.tar.gz" --only-show-errors
msize="$(stat -c %s "$S/backup-media.tar.gz")"
# backups/LATEST goes last and names this dump by digest, so the standby on LXC 119 never
# restores half a backup: "<day> <sha256 of the dump> <sha256 of the media> <dump bytes>".
# Line 2 holds the row counts read above. Line 3 holds the Authentik version that wrote the
# database, so the standby refuses to serve it from a different version. Line 4 holds when the
# dump began, which the planned return compares with the time of its hold. Line 5 holds the
# stamp of the copy from the lab that this database descends from, so the standby never replaces
# the cutover database with a backup of an earlier copy.
ver="$(sed -n 's#^[[:space:]]*image:[[:space:]]*ghcr\.io/goauthentik/server:##p' "$D/docker-compose.yml" | head -n 1 | tr -d '[:space:]')"
[ -n "$ver" ] || { echo "authentik-backup: could not read the server image tag from $D/docker-compose.yml."; exit 1; }
printf '%s %s %s %s\n%s\nversion=%s\ntaken=%s\ncopy=%s\n' "$day" "$(sha256sum "$S/backup.dump" | cut -d' ' -f1)" "$(sha256sum "$S/backup-media.tar.gz" | cut -d' ' -f1)" "$size" "$counts" "$ver" "$taken" "$(cat "$S/restored-stamp")" > "$S/LATEST"
aws s3 cp "$S/LATEST" "s3://$BUCKET/backups/LATEST" --only-show-errors
shred -u "$S/backup.dump"
rm -f "$S/backup-media.tar.gz"
date -u +%FT%TZ > "$S/last-backup"
echo "authentik-backup: wrote backups/$day and backups/LATEST: database $size bytes, media $msize bytes, $counts"
