#!/bin/bash
# authentik-sync.sh — converge the Authentik host from its bucket (PET-932).
#
# A systemd timer runs this every two minutes. Terraform owns everything it reads:
#   s3://$BUCKET/config/        compose template, settings.env, this script, the backup script
#   SSM $PARAM_PREFIX/env       Authentik's .env, copied from LXC 119 (SecureString)
#   SSM $PARAM_PREFIX/tunnel_token          the authentik-aws tunnel token (SecureString)
#   SSM $PARAM_PREFIX/tailscale_authkey     optional; joins the tailnet once
#   s3://$BUCKET/migrate/       the database dump and media from LXC 119, with a READY stamp
# scripts/seed-authentik-aws.sh writes the parameters and the migrate/ objects, and Pedro runs it.
#
# Safe by default:
#   - It never starts an empty Authentik. A fresh install serves its initial-setup flow to anyone
#     who reaches it, so the stack stays down until the first database copy is restored.
#   - It restores a newer copy only while settings.env says ACCEPT_RESTORE=true. Terraform sets
#     that false in the change that moves auth.pdlab.dev here.
#   - It leaves the stack alone while state/HOLD exists (a planned return to the lab).
#   - It moves between Authentik versions one release line per run, along UPGRADE_PATH, because
#     Authentik refuses to skip a line and cannot downgrade. Each hop dumps the database first,
#     and a hop that fails or is cut off is put back from that dump and not tried again until
#     someone removes state/upgrade-blocked (PET-932).
#   - Waiting is exit 0 with a "waiting:" line; any failed read or command is exit 1, so
#     `systemctl status authentik-sync` and the journal show it.
# Every run writes state/status.json with what it examined. It carries the row counts of the
# restored copy, which scripts/seed-authentik-aws.sh compares with LXC 119's own counts.
set -euo pipefail
umask 077

: "${BUCKET:?}" "${AWS_REGION:?}"
# AUTHENTIK_DIR, APP_UID and UNIT_DIR exist for scripts/test-authentik-sync.sh. The host uses
# the defaults.
D="${AUTHENTIK_DIR:-/opt/authentik}"
APP_UID="${APP_UID:-1000}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
S="$D/state"
install -d -m 0700 "$D/config" "$S"
# The server and worker run as UID 1000 and read these bind mounts, so they cannot be root-only.
for d in media certs custom-templates; do
  [ -d "$D/$d" ] || install -d -m 0755 -o "$APP_UID" -g "$APP_UID" "$D/$d"
done
export AWS_REGION
log() { echo "authentik-sync: $*"; }

status() { # $1 phase, $2 detail
  local health
  # A missing container makes `docker inspect -f` print an empty line and then fail, so the
  # fallback `|| echo absent` made "\nabsent", a raw newline inside a JSON string. Read the value
  # alone, and fall back after it, so status.json always parses.
  health="$(docker inspect -f '{{.State.Health.Status}}' authentik-server-1 2>/dev/null)" || health=""
  health="$(printf '%s' "$health" | tr -d '[:space:]')"
  [ -n "$health" ] || health=absent
  printf '{"checked_at":"%s","phase":"%s","detail":"%s","server_health":"%s","restored_stamp":"%s","restored_counts":"%s","accept_restore":"%s","version":"%s","target_version":"%s"}\n' \
    "$(date -u +%FT%TZ)" "$1" "$2" "$health" "$(cat "$S/restored-stamp" 2>/dev/null || true)" "$(cat "$S/restored-counts" 2>/dev/null || true)" "${ACCEPT_RESTORE:-unknown}" \
    "$(cat "$S/version" 2>/dev/null || true)" "${AUTHENTIK_VERSION:-unknown}" \
    > "$S/status.json"
  # Publish it, so scripts/seed-authentik-aws.sh can wait for this exact copy. The host role may
  # write only backups/. A failed upload must not hide the phase, so it only warns.
  aws s3 cp "$S/status.json" "s3://$BUCKET/backups/status.json" --only-show-errors \
    || echo "authentik-sync: could not publish status.json to s3://$BUCKET/backups/"
}

# ── 1. Config from the bucket ──────────────────────────────────────────────────────────────────
aws s3 sync "s3://$BUCKET/config/" "$D/config/" --only-show-errors
for f in compose.yml.tmpl settings.env authentik-sync.sh authentik-backup.sh; do
  [ -s "$D/config/$f" ] || { log "config/$f is missing or empty in s3://$BUCKET. Run the aws-apply for environments/authentik."; status error "config/$f missing"; exit 1; }
done
# shellcheck disable=SC1091
. "$D/config/settings.env"
: "${PARAM_PREFIX:?settings.env sets no PARAM_PREFIX}" "${ACCEPT_RESTORE:?settings.env sets no ACCEPT_RESTORE}"
# A changed script runs at once, in place of this one. Otherwise the old script would act on the
# new settings for one run, and a setting such as UPGRADE_PATH needs the script it shipped with.
if ! cmp -s "$D/config/authentik-sync.sh" "$D/bin/authentik-sync.sh"; then
  install -m 0700 "$D/config/authentik-sync.sh" "$D/bin/authentik-sync.sh"
  if [ -z "${AUTHENTIK_SYNC_REEXEC:-}" ]; then
    log "the script changed in the bucket. Running the new one."
    AUTHENTIK_SYNC_REEXEC=1 exec "$D/bin/authentik-sync.sh"
  fi
fi
install -m 0700 "$D/config/authentik-backup.sh" "$D/bin/authentik-backup.sh"

# ── 1b. Which Authentik version runs ───────────────────────────────────────────────────────────
# config/compose.yml.tmpl carries a placeholder, not a tag. This script writes the tag of the
# version that runs here, so a hand-run `docker compose` never jumps the database ahead.
# state/version is that version. AUTHENTIK_VERSION in settings.env is where the host is going.
: "${AUTHENTIK_VERSION:?settings.env sets no AUTHENTIK_VERSION}"
UPGRADE_PATH="${UPGRADE_PATH:-}"
VER_RE='^20[0-9]{2}\.[0-9]{1,2}\.[0-9]+$'
[[ "$AUTHENTIK_VERSION" =~ $VER_RE ]] || { log "AUTHENTIK_VERSION '$AUTHENTIK_VERSION' is not a release tag."; status error "bad AUTHENTIK_VERSION"; exit 1; }
cur="$(cat "$S/version" 2>/dev/null || true)"
if [ -z "$cur" ]; then
  # A host from before this script kept the version: read the tag of the server that exists.
  img="$(docker inspect -f '{{.Config.Image}}' authentik-server-1 2>/dev/null)" || img=""
  img="$(printf '%s' "$img" | tr -d '[:space:]')"
  if [[ "${img##*:}" =~ $VER_RE ]]; then
    cur="${img##*:}"
  elif [ ! -s "$S/restored-stamp" ]; then
    cur="$AUTHENTIK_VERSION"   # no database yet: the first copy arrives at this version
  else
    log "state/version is missing and no server container names a tag, so the version that wrote this database is unknown. Write it to $S/version."
    status error "running version unknown"; exit 1
  fi
  echo "$cur" > "$S/version"
  log "recorded the running version: $cur"
fi
[[ "$cur" =~ $VER_RE ]] || { log "state/version holds '$cur', which is not a release tag."; status error "bad state/version"; exit 1; }
grep -q '__AUTHENTIK_TAG__' "$D/config/compose.yml.tmpl" \
  || { log "config/compose.yml.tmpl carries no __AUTHENTIK_TAG__ placeholder. Run the aws-apply for environments/authentik."; status error "compose file has no tag placeholder"; exit 1; }
render_compose() { # $1 version
  sed "s/__AUTHENTIK_TAG__/$1/g" "$D/config/compose.yml.tmpl" > "$D/docker-compose.yml.new"
  chmod 0600 "$D/docker-compose.yml.new"
  mv "$D/docker-compose.yml.new" "$D/docker-compose.yml"
}
render_compose "$cur"
# The server and worker run as UID 1000. From 2025.12 they keep files under /data. Docker makes
# a missing bind source as root, so this sets the owner each run and does not only create it.
install -d -m 0755 -o "$APP_UID" -g "$APP_UID" "$D/data"

if [ ! -f "$UNIT_DIR/authentik-backup.timer" ]; then
  printf '[Unit]\nDescription=Nightly Authentik dump to S3 (PET-932)\nAfter=docker.service\n\n[Service]\nType=oneshot\nEnvironmentFile=/opt/authentik/bootstrap.env\nExecStart=/opt/authentik/bin/authentik-backup.sh\n' \
    > "$UNIT_DIR/authentik-backup.service"
  printf '[Unit]\nDescription=Run authentik-backup nightly\n\n[Timer]\nOnCalendar=*-*-* 07:30:00 UTC\nPersistent=true\n\n[Install]\nWantedBy=timers.target\n' \
    > "$UNIT_DIR/authentik-backup.timer"
  systemctl daemon-reload
  systemctl enable --now authentik-backup.timer
  log "installed the nightly backup timer"
fi

# ── 2. Secrets from Parameter Store ────────────────────────────────────────────────────────────
# Prints the value, or nothing when the parameter does not exist. Any other error stops the run.
param() {
  local out err
  err="$(mktemp)"
  if out="$(aws ssm get-parameter --with-decryption --name "$PARAM_PREFIX/$1" --query Parameter.Value --output text 2>"$err")"; then
    printf '%s' "$out"
  elif grep -q ParameterNotFound "$err"; then
    :
  else
    log "reading $PARAM_PREFIX/$1 failed: $(head -c 200 "$err")"
    status error "parameter read failed: $1"
    exit 1
  fi
  shred -u "$err" 2>/dev/null || true
}

envv="$(param env)"
[ -n "$envv" ] || { log "waiting: $PARAM_PREFIX/env is not set. Pedro runs scripts/seed-authentik-aws.sh."; status waiting "no env parameter"; exit 0; }
grep -q '^AUTHENTIK_SECRET_KEY=' <<<"$envv" && grep -q '^PG_PASS=' <<<"$envv" \
  || { log "$PARAM_PREFIX/env holds no AUTHENTIK_SECRET_KEY or PG_PASS line. Re-run the seed script."; status error "env parameter incomplete"; exit 1; }
printf '%s\n' "$envv" > "$D/.env.new"
cmp -s "$D/.env.new" "$D/.env" 2>/dev/null && shred -u "$D/.env.new" || { mv "$D/.env.new" "$D/.env"; log "wrote .env from $PARAM_PREFIX/env"; }
unset envv

tok="$(param tunnel_token)"
[ -n "$tok" ] || { log "waiting: $PARAM_PREFIX/tunnel_token is not set. Pedro runs scripts/seed-authentik-aws.sh."; status waiting "no tunnel token"; exit 0; }
printf 'TUNNEL_TOKEN=%s\n' "$tok" > "$D/.tunnel.env.new"
cmp -s "$D/.tunnel.env.new" "$D/.tunnel.env" 2>/dev/null && shred -u "$D/.tunnel.env.new" || mv "$D/.tunnel.env.new" "$D/.tunnel.env"
unset tok

# Tailscale is optional: the host joins once, with Tailscale SSH, when a key exists.
if [ ! -f "$S/tailscale-joined" ]; then
  tsk="$(param tailscale_authkey)"
  if [ -n "$tsk" ]; then
    if ! command -v tailscale >/dev/null; then
      dnf -y config-manager --add-repo https://pkgs.tailscale.com/stable/amazon-linux/2023/tailscale.repo
      dnf -y install tailscale
      systemctl enable --now tailscaled
    fi
    printf '%s' "$tsk" > "$S/ts.key"
    tailscale up --auth-key="file:$S/ts.key" --hostname=authentik-aws --ssh
    shred -u "$S/ts.key"
    touch "$S/tailscale-joined"
    log "joined the tailnet as authentik-aws"
  fi
  unset tsk
fi

COUNT_SQL="select 'users=' || (select count(*) from authentik_core_user) || ' groups=' || (select count(*) from authentik_core_group) || ' apps=' || (select count(*) from authentik_core_application) || ' providers=' || (select count(*) from authentik_core_provider) || ' events=' || (select count(*) from authentik_events_event);"

cd "$D"
dc() { docker compose --project-directory "$D" -f "$D/docker-compose.yml" "$@"; }

# ── 3. Restore a database copy from the lab ────────────────────────────────────────────────────
# migrate/READY holds one line: "<stamp> <sha256 of authentik.dump> <sha256 of media.tar.gz>".
ready=""
if aws s3api head-object --bucket "$BUCKET" --key migrate/READY >/dev/null 2>&1; then
  ready="$(aws s3 cp "s3://$BUCKET/migrate/READY" - --only-show-errors)"
fi
have="$(cat "$S/restored-stamp" 2>/dev/null || true)"
stamp="$(awk '{print $1}' <<<"$ready")"

if [ -n "$stamp" ] && [ "$stamp" != "$have" ]; then
  if [ "$ACCEPT_RESTORE" != "true" ]; then
    log "refused: migrate/READY offers copy $stamp, but ACCEPT_RESTORE=$ACCEPT_RESTORE. This host is the live Authentik."
  elif [ "$cur" != "$AUTHENTIK_VERSION" ]; then
    log "refused: migrate/READY offers copy $stamp, but this host is between versions ($cur, going to $AUTHENTIK_VERSION)."
  else
    log "restoring copy $stamp from the lab (had: ${have:-none})"
    status restoring "$stamp"
    aws s3 cp "s3://$BUCKET/migrate/authentik.dump" "$S/restore.dump" --only-show-errors
    aws s3 cp "s3://$BUCKET/migrate/media.tar.gz" "$S/media.tar.gz" --only-show-errors
    [ "$(sha256sum "$S/restore.dump" | cut -d' ' -f1)" = "$(awk '{print $2}' <<<"$ready")" ] \
      || { log "authentik.dump does not match its READY digest. Re-run the seed script."; rm -f "$S/restore.dump" "$S/media.tar.gz"; status error "dump digest mismatch"; exit 1; }
    [ "$(sha256sum "$S/media.tar.gz" | cut -d' ' -f1)" = "$(awk '{print $3}' <<<"$ready")" ] \
      || { log "media.tar.gz does not match its READY digest. Re-run the seed script."; rm -f "$S/restore.dump" "$S/media.tar.gz"; status error "media digest mismatch"; exit 1; }
    dc stop server worker cloudflared 2>/dev/null || true
    # From here the database is being replaced. Drop the marker first, so a restore that fails or
    # stops halfway leaves no marker, and no later run starts the stack on a partial database.
    rm -f "$S/restored-stamp" "$S/restored-counts"
    have=""
    dc up -d --wait postgresql
    # The role and database come from .env, inside the container, so no value reaches argv here.
    dc exec -T postgresql sh -c 'dropdb -U "$POSTGRES_USER" --if-exists --force "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" -O "$POSTGRES_USER" "$POSTGRES_DB"'
    dc exec -T postgresql sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --role="$POSTGRES_USER" --exit-on-error' < "$S/restore.dump"
    tables="$(dc exec -T postgresql sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "select count(*) from information_schema.tables where table_schema = '"'"'public'"'"'"')"
    users="$(dc exec -T postgresql sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "select count(*) from authentik_core_user"')"
    [ "${tables:-0}" -gt 50 ] && [ "${users:-0}" -gt 0 ] \
      || { log "the restore left $tables tables and $users users, which is not an Authentik database. Stack stays down."; status error "restore check failed"; exit 1; }
    # Row counts of this copy, read before the stack starts and writes its own rows. The seed
    # script reads the same counts on LXC 119 and refuses a final copy that differs. This query
    # must equal COUNT_SQL in scripts/seed-authentik-aws.sh.
    counts="$(dc exec -T postgresql sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tA -v probe=counts' <<<"$COUNT_SQL" | tr -d '\r\n' || true)"
    grep -Eq '^users=[0-9]+ groups=[0-9]+ apps=[0-9]+ providers=[0-9]+ events=[0-9]+$' <<<"$counts" \
      || { log "could not read the restored copy's row counts (got '${counts:0:80}'). Stack stays down."; status error "count read failed"; exit 1; }
    # Keep one earlier media folder as a rollback, never more, so restores cannot fill the disk.
    find "$S" -maxdepth 1 -type d -name 'media.before-*' -exec rm -rf {} +
    [ ! -d "$D/media" ] || mv "$D/media" "$S/media.before-$stamp"
    install -d -m 0755 -o "$APP_UID" -g "$APP_UID" "$D/media"
    (umask 022 && tar -xzf "$S/media.tar.gz" -C "$D/media" --no-same-owner)
    chown -R "$APP_UID:$APP_UID" "$D/media"
    shred -u "$S/restore.dump"
    rm -f "$S/media.tar.gz"
    echo "$counts" > "$S/restored-counts"
    echo "$stamp" > "$S/restored-stamp"
    have="$stamp"
    log "restored copy $stamp: $tables tables, $counts"
  fi
fi

if [ -z "$have" ]; then
  log "waiting: no database copy restored yet, so the stack stays down. An empty Authentik would serve its initial-setup flow to anyone."
  status waiting "no restored copy"
  exit 0
fi

# ── 4. A planned return to the lab holds the stack down ───────────────────────────────────────
# scripts/authentik-return-to-lab.sh writes state/HOLD before it stops the server and worker, so
# this timer does not start them again while the last backup travels to LXC 119. Removing the
# file releases the hold on the next run. Postgres keeps running, so the backup still works.
if [ -e "$S/HOLD" ]; then
  log "held: state/HOLD is present ($(head -c 80 "$S/HOLD" | tr -d '\n"\\')), so the server and worker stay as they are."
  status held "state/HOLD present"
  exit 0
fi

# ── 5. Move one release line toward AUTHENTIK_VERSION ──────────────────────────────────────────
# One hop per run, so each run is short, the status names each step, and a reboot resumes it.
ver_gt() { [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n 1)" = "$1" ]; }
converge() { dc up -d --remove-orphans --wait --wait-timeout 300; }

# Restore the dump from before the hop to $1 and start the version that wrote it. The marker
# goes first, so no later run tries the hop again by itself.
put_back() {
  local to="$1" dump="$S/upgrade-pre-$1.dump"
  echo "$to" > "$S/upgrade-blocked"
  dc stop server worker || true
  render_compose "$cur"
  [ -s "$dump" ] || { log "no dump at $dump, so the $cur database cannot be put back. The stack stays down."; status error "upgrade to $to failed and its dump is missing"; exit 1; }
  dc up -d --wait postgresql
  dc exec -T postgresql sh -c 'dropdb -U "$POSTGRES_USER" --if-exists --force "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" -O "$POSTGRES_USER" "$POSTGRES_DB"' \
    && dc exec -T postgresql sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --role="$POSTGRES_USER" --exit-on-error' < "$dump" \
    || { log "the restore of the $cur dump FAILED. The stack stays down. The dump is at $dump and in the bucket."; status error "upgrade to $to failed and the restore failed"; exit 1; }
  rm -f "$S/upgrade-inflight"
  converge || { log "the $cur stack did not come back healthy after the restore."; status error "upgrade to $to failed, $cur not healthy after restore"; exit 1; }
  log "put back: the $cur database from before the hop serves again."
}

# state/upgrade-inflight exists from the moment a new version may start migrating the database
# until state/version names it. A run that finds it was cut off in between (a reboot, a kill),
# so the database may be half migrated and the old version must not open it.
if [ -s "$S/upgrade-inflight" ]; then
  inflight="$(cat "$S/upgrade-inflight")"
  if [ "$inflight" = "$cur" ]; then
    rm -f "$S/upgrade-inflight" "$S/upgrade-blocked"   # the hop finished; only the cleanup was cut off
  else
    [[ "$inflight" =~ $VER_RE ]] || { log "state/upgrade-inflight holds '$inflight', which is not a release tag. The stack stays as it is."; status error "bad state/upgrade-inflight"; exit 1; }
    log "the hop to $inflight was cut off before it finished. Putting the $cur database back."
    put_back "$inflight"
    status error "upgrade to $inflight was cut off, put back to $cur"
    exit 1
  fi
fi

if [ "$cur" != "$AUTHENTIK_VERSION" ]; then
  ver_gt "$AUTHENTIK_VERSION" "$cur" \
    || { log "refused: AUTHENTIK_VERSION is $AUTHENTIK_VERSION, older than the $cur that runs. Authentik cannot downgrade."; converge || true; status error "downgrade refused, runs $cur"; exit 1; }
  next=""
  for v in $UPGRADE_PATH; do
    [[ "$v" =~ $VER_RE ]] || { log "UPGRADE_PATH holds '$v', which is not a release tag."; converge || true; status error "bad UPGRADE_PATH"; exit 1; }
    if [ -z "$next" ] && ver_gt "$v" "$cur"; then next="$v"; fi
    last="$v"
  done
  [ -n "$next" ] && [ "${last:-}" = "$AUTHENTIK_VERSION" ] \
    || { log "refused: UPGRADE_PATH ('$UPGRADE_PATH') does not lead from $cur to $AUTHENTIK_VERSION. Authentik refuses to skip a release line, so the path names each one."; converge || true; status error "no upgrade path from $cur"; exit 1; }
  if [ "$(cat "$S/upgrade-blocked" 2>/dev/null || true)" = "$next" ]; then
    log "the hop to $next failed earlier. Read the journal, then remove $S/upgrade-blocked to try again."
    converge || { status error "stack not healthy at $cur"; exit 1; }
    status error "upgrade to $next failed earlier, runs $cur"
    exit 1
  fi

  log "upgrade: $cur -> $next (going to $AUTHENTIK_VERSION)"
  status upgrading "$cur -> $next"
  # Pull while the old version still serves, so a failed pull costs no downtime and may repeat.
  render_compose "$next"
  if ! dc pull -q server; then
    render_compose "$cur"
    log "could not pull the $next image. Nothing was stopped."
    converge || true
    status error "pull of $next failed, runs $cur"; exit 1
  fi
  render_compose "$cur"
  # From here the hop costs downtime. The marker goes first, so a failure of any command below
  # stops the next run from taking sign-in down again every two minutes. Success removes it.
  echo "$next" > "$S/upgrade-blocked"
  dc stop server worker
  dc up -d --wait postgresql
  # The way back for this hop: an exact dump, taken while nothing writes.
  rm -f "$S"/upgrade-pre-*.dump
  dump="$S/upgrade-pre-$next.dump"
  dc exec -T postgresql sh -c 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$dump" || true
  size="$(stat -c %s "$dump" 2>/dev/null || echo 0)"
  if [ "$size" -le 100000 ] || ! aws s3 cp "$dump" "s3://$BUCKET/backups/upgrade/from-$cur-to-$next.dump" --only-show-errors; then
    log "the dump before $next is $size bytes or did not upload, so the hop does not start. $cur starts again."
    converge || true
    status error "dump before $next failed, runs $cur"; exit 1
  fi
  log "dumped the $cur database before the hop: $size bytes, also at backups/upgrade/from-$cur-to-$next.dump"

  echo "$next" > "$S/upgrade-inflight"
  render_compose "$next"
  # The server migrates the database when it starts. 900 s, because a hop can carry many migrations.
  if dc up -d --wait --wait-timeout 900 server worker; then
    echo "$next" > "$S/version"
    rm -f "$S/upgrade-inflight" "$S/upgrade-blocked"
    docker image rm "ghcr.io/goauthentik/server:$cur" >/dev/null 2>&1 || true
    log "upgraded: $cur -> $next, server and worker healthy"
    cur="$next"
  else
    log "the $next server or worker did not come up healthy. Putting the $cur database back. Last server lines:"
    dc logs --no-color --tail 30 server 2>&1 | sed 's/^/  | /' || true
    put_back "$next"
    status error "upgrade to $next failed, put back to $cur"
    exit 1
  fi
fi

# What a person would read on this host before an upgrade, written to the bucket. The host has no
# inbound path, and SSM can be closed to the operator (2026-12-08), so the host reports on itself.
# The reads are fixed and read-only. No value from .env is printed. A read that fails prints its
# error as the value, and the report never fails the run.
report() {
  local out="$S/report.txt" net
  q() { dc exec -T postgresql sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tA' <<<"$1" 2>&1 | tr '\n' ';' | cut -c1-300; }
  {
    echo "checked_at=$(date -u +%FT%TZ)"
    echo "version=$cur"
    echo "target_version=$AUTHENTIK_VERSION"
    echo "upgrade_path=$UPGRADE_PATH"
    echo "upgrade_blocked=$(cat "$S/upgrade-blocked" 2>/dev/null || echo no)"
    echo "duplicate_group_names=$(q "select name || ' x' || count(*) from authentik_core_group group by name having count(*) > 1")"
    echo "tenant_schemas=$(q "select schema_name from authentik_tenants_tenant")"
    echo "rac_providers=$(q "select count(*) from authentik_providers_rac_racprovider")"
    echo "ak_groups_in_expression_policies=$(q "select count(*) from authentik_policies_expression_expressionpolicy where expression like '%ak_groups%'")"
    echo "ak_groups_in_property_mappings=$(q "select count(*) from authentik_core_propertymapping where expression like '%ak_groups%'")"
    echo "postgres_max_connections=$(q "show max_connections")"
    echo "postgres_connections=$(q "select count(*) from pg_stat_activity")"
    net="$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' authentik-server-1 2>&1 | tr -d '\n')"
    echo "server_networks=$net"
    for n in $net; do echo "network_subnets_$n=$(docker network inspect -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' "$n" 2>&1 | tr -d '\n')"; done
    echo "trusted_proxy_cidrs_in_env_file=$(grep -c '^AUTHENTIK_LISTEN__TRUSTED_PROXY_CIDRS=' "$D/.env" 2>/dev/null || true)"
    echo "trusted_proxy_cidrs_in_compose=$(grep -c 'AUTHENTIK_LISTEN__TRUSTED_PROXY_CIDRS' "$D/docker-compose.yml" 2>/dev/null || true)"
    echo "disk_root=$(df -Pk / 2>&1 | tail -n 1 | awk '{print "size_kb=" $2 " used_kb=" $3 " free_kb=" $4}')"
    echo "disk_docker=$(docker system df --format '{{.Type}}:{{.Size}}/reclaimable:{{.Reclaimable}}' 2>&1 | tr '\n' ' ')"
    echo "size_kb_media=$(du -sk "$D/media" 2>/dev/null | cut -f1)"
    echo "size_kb_database=$(du -sk "$D/database" 2>/dev/null | cut -f1)"
    echo "memory_mb=$(free -m 2>&1 | awk 'NR==2{print "total=" $2 " used=" $3 " available=" $7}')"
    echo "tailscale_joined=$([ -f "$S/tailscale-joined" ] && echo yes || echo no)"
    echo "last_backup=$(cat "$S/last-backup" 2>/dev/null || echo none)"
  } > "$out" 2>&1
  aws s3 cp "$out" "s3://$BUCKET/backups/report.txt" --only-show-errors
}

# ── 6. Converge the stack ──────────────────────────────────────────────────────────────────────
converge \
  || { log "docker compose up did not reach healthy within 300 s"; status error "stack not healthy"; exit 1; }
report || log "could not write or publish the host report. The run goes on."
if [ "$cur" != "$AUTHENTIK_VERSION" ]; then
  status upgrading "runs $cur, going to $AUTHENTIK_VERSION, copy $have"
  log "ok: runs $cur, healthy. The next run takes the next hop toward $AUTHENTIK_VERSION."
  exit 0
fi
rm -f "$S"/upgrade-blocked
status ok "stack healthy, copy $have, version $cur"
log "ok: config synced, copy $have, version $cur, stack healthy"
