#!/usr/bin/env bash
# test-authentik-sync.sh — drive environments/authentik/files/authentik-sync.sh against fake aws,
# docker and systemctl commands (PET-932). The host gate is what this proves: the stack never
# starts without a restored copy, a failed restore leaves no marker, a refused copy changes
# nothing, and a bad digest stops the run. Each case prints what it checked. Any failure exits 1.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
SYNC="$PWD/environments/authentik/files/authentik-sync.sh"
[ -f "$SYNC" ] || { echo "FAIL: $SYNC is missing"; exit 1; }

ROOT="$(mktemp -d)"
trap 'rm -rf "$ROOT"' EXIT
FAKE="$ROOT/bin"; mkdir -p "$FAKE"
PASS=0; FAIL=0
ok()   { PASS=$((PASS + 1)); echo "  ok: $*"; }
bad()  { FAIL=$((FAIL + 1)); echo "  FAIL: $*"; }

# ── Fakes ──────────────────────────────────────────────────────────────────────────────────────
# aws: s3 and ssm against directories. $FAKE_S3/<key> is the bucket, $FAKE_SSM/<name> a parameter.
cat > "$FAKE/aws" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
key_of() { printf '%s' "${1#s3://*/}"; }
case "$1 $2" in
  "s3 sync") mkdir -p "$4"; cp -R "$FAKE_S3/$(key_of "$3")." "$4" ;;
  "s3 cp")
    src="$3"; dst="$4"
    if [ "${src#s3://}" != "$src" ]; then
      f="$FAKE_S3/$(key_of "$src")"; [ -f "$f" ] || { echo "fatal error: 404 $src" >&2; exit 1; }
      if [ "$dst" = - ]; then cat "$f"; else cp "$f" "$dst"; fi
    else
      f="$FAKE_S3/$(key_of "$dst")"; mkdir -p "$(dirname "$f")"; cp "$src" "$f"
    fi ;;
  "s3api head-object") k=""; while [ $# -gt 0 ]; do [ "$1" = --key ] && k="$2"; shift; done; [ -f "$FAKE_S3/$k" ] ;;
  "ssm get-parameter")
    n=""; while [ $# -gt 0 ]; do [ "$1" = --name ] && n="$2"; shift; done
    f="$FAKE_SSM/$(basename "$n")"
    [ -f "$f" ] || { echo "An error occurred (ParameterNotFound) when calling the GetParameter operation" >&2; exit 254; }
    cat "$f" ;;
  *) echo "fake aws: unhandled $*" >&2; exit 2 ;;
esac
SH
# docker: logs every compose call. exec answers the restore checks; FAIL_RESTORE=1 fails pg_restore.
cat > "$FAKE/docker" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
echo "$*" >> "$DOCKER_LOG"
case "$1" in
  # A missing container: docker inspect -f prints an empty line, then fails.
  inspect) [ "${NO_CONTAINER:-0}" = 1 ] && { echo; exit 1; }
    case "$*" in *.Config.Image*) echo "ghcr.io/goauthentik/server:${RUNNING_TAG:-2024.12.5}" ;; *) echo healthy ;; esac; exit 0 ;;
  compose) ;;
  *) exit 0 ;;
esac
all="$*"
# The tag the compose file on disk names when this call runs, as the real docker would read it.
tag="$(sed -n 's#.*goauthentik/server:##p' "$AUTHENTIK_DIR/docker-compose.yml" 2>/dev/null | head -n 1)"
echo "  tag=$tag" >> "$DOCKER_LOG"
case "$all" in
  *" pull "*) [ "${FAIL_PULL:-0}" = 1 ] && exit 1; exit 0 ;;
  *pg_dump*) [ "${SMALL_DUMP:-0}" = 1 ] && { echo tiny; exit 0; }; head -c 200000 /dev/zero; exit 0 ;;
  *" up "*"server worker"*) [ "$tag" = "${FAIL_UP_TAG:-none}" ] && exit 1; exit 0 ;;
  *probe=counts*) cat > /dev/null; [ "${FAIL_COUNTS:-0}" = 1 ] && { echo "ERROR: relation missing"; exit 0; }; echo "users=3 groups=2 apps=4 providers=4 events=57"; exit 0 ;;
  *pg_restore*) cat > /dev/null; [ "${FAIL_RESTORE:-0}" = 1 ] && exit 1; exit 0 ;;
  *information_schema*) echo 120 ;;
  *authentik_core_user*) echo 3 ;;
esac
exit 0
SH
printf '#!/usr/bin/env bash\nexit 0\n' > "$FAKE/systemctl"
chmod +x "$FAKE"/*

# ── Fixture ────────────────────────────────────────────────────────────────────────────────────
fresh() { # $1 ACCEPT_RESTORE value
  CASE="$ROOT/case$((PASS + FAIL))-$RANDOM"
  export FAKE_S3="$CASE/s3" FAKE_SSM="$CASE/ssm" DOCKER_LOG="$CASE/docker.log"
  export AUTHENTIK_DIR="$CASE/opt" UNIT_DIR="$CASE/units" APP_UID="$(id -u)"
  mkdir -p "$FAKE_S3/config" "$FAKE_SSM" "$AUTHENTIK_DIR/bin" "$UNIT_DIR"
  : > "$DOCKER_LOG"
  printf 'services:\n  server:\n    image: ghcr.io/goauthentik/server:__AUTHENTIK_TAG__\n' > "$FAKE_S3/config/compose.yml.tmpl"
  TARGET=2024.12.5; UPATH=""
  cp "$SYNC" "$FAKE_S3/config/authentik-sync.sh"
  printf '#!/bin/bash\nexit 0\n' > "$FAKE_S3/config/authentik-backup.sh"
  settings "$1"
}
settings() { printf 'BUCKET=b\nPARAM_PREFIX=/petedio-authentik\nAWS_REGION=us-east-2\nACCEPT_RESTORE=%s\nAUTHENTIK_VERSION=%s\nUPGRADE_PATH="%s"\n' "$1" "${TARGET:-2024.12.5}" "${UPATH:-}" > "$FAKE_S3/config/settings.env"; }
seed_secrets() {
  printf 'AUTHENTIK_SECRET_KEY=fake\nPG_PASS=fake\n' > "$FAKE_SSM/env"
  echo "fake-token" > "$FAKE_SSM/tunnel_token"
}
offer_copy() { # $1 stamp, $2 "bad" to corrupt the dump digest
  mkdir -p "$FAKE_S3/migrate" "$CASE/media-src"
  echo "dump $1" > "$FAKE_S3/migrate/authentik.dump"
  echo "icon $1" > "$CASE/media-src/icon.png"
  tar -czf "$FAKE_S3/migrate/media.tar.gz" -C "$CASE/media-src" .
  d="$(sha256sum "$FAKE_S3/migrate/authentik.dump" | cut -d' ' -f1)"
  [ "${2:-}" = bad ] && d="0000"
  printf '%s %s %s\n' "$1" "$d" "$(sha256sum "$FAKE_S3/migrate/media.tar.gz" | cut -d' ' -f1)" > "$FAKE_S3/migrate/READY"
}
run() { # prints the exit code; output goes to $CASE/out
  set +e
  PATH="$FAKE:$PATH" BUCKET=b AWS_REGION=us-east-2 bash "$SYNC" > "$CASE/out" 2>&1
  echo $?
  set -e
}
started()  { grep -q -- '--remove-orphans' "$DOCKER_LOG"; }
stamp()    { cat "$AUTHENTIK_DIR/state/restored-stamp" 2>/dev/null || true; }
says()     { grep -q -- "$1" "$CASE/out"; }

echo "case 1: no env parameter"
fresh true
rc="$(run)"
[ "$rc" = 0 ] && says "waiting: /petedio-authentik/env" && ! started && ok "exit 0, waits, stack not started" || bad "rc=$rc; $(tail -n 2 "$CASE/out")"

echo "case 2: secrets but no copy"
fresh true; seed_secrets
rc="$(NO_CONTAINER=1 run)"
[ "$(jq -r .server_health "$FAKE_S3/backups/status.json" 2>/dev/null)" = absent ] && ok "a missing server container writes status.json that parses, with server_health absent" || bad "status.json: $(cat "$FAKE_S3/backups/status.json" 2>/dev/null)"
[ "$rc" = 0 ] && says "waiting: no database copy" && ! started && [ -z "$(stamp)" ] && ok "exit 0, waits, no marker, stack not started" || bad "rc=$rc; $(tail -n 2 "$CASE/out")"

echo "case 3: a good copy, then a failed second restore, then the restore closed"
fresh true; seed_secrets; offer_copy S1
rc="$(run)"
[ "$rc" = 0 ] && [ "$(stamp)" = S1 ] && started && [ -f "$AUTHENTIK_DIR/media/icon.png" ] && ok "copy S1 restored, media extracted, stack started" || bad "rc=$rc stamp=$(stamp); $(tail -n 3 "$CASE/out")"
[ "$(jq -r .phase "$FAKE_S3/backups/status.json")" = ok ] && [ "$(jq -r .restored_stamp "$FAKE_S3/backups/status.json")" = S1 ] && ok "status.json published with phase ok and stamp S1" || bad "status.json: $(cat "$FAKE_S3/backups/status.json" 2>/dev/null)"
[ "$(jq -r .restored_counts "$FAKE_S3/backups/status.json")" = "users=3 groups=2 apps=4 providers=4 events=57" ] && ok "status.json carries the restored copy's row counts" || bad "restored_counts: $(jq -r .restored_counts "$FAKE_S3/backups/status.json")"
offer_copy S2; : > "$DOCKER_LOG"
rc="$(FAIL_RESTORE=1 run)"
[ "$rc" != 0 ] && [ -z "$(stamp)" ] && ! started && ok "failed restore exits $rc and leaves no marker" || bad "rc=$rc stamp=$(stamp)"
settings false; : > "$DOCKER_LOG"
rc="$(run)"
[ "$rc" = 0 ] && says "refused" && says "waiting: no database copy" && ! started && ok "after a failed restore, a closed restore keeps the stack down" || bad "rc=$rc started=$(started && echo yes || echo no); $(tail -n 3 "$CASE/out")"

echo "case 4: a copy offered while the restore is closed"
fresh false; seed_secrets; offer_copy S1
rc="$(run)"
[ "$rc" = 0 ] && says "refused" && ! started && [ -z "$(stamp)" ] && ok "refused, no marker, stack not started" || bad "rc=$rc; $(tail -n 3 "$CASE/out")"

echo "case 5: a copy whose digest does not match"
fresh true; seed_secrets; offer_copy S1 bad
rc="$(run)"
[ "$rc" = 1 ] && says "does not match its READY digest" && ! started && [ -z "$(stamp)" ] && ok "exit 1, no marker, stack not started" || bad "rc=$rc; $(tail -n 3 "$CASE/out")"

echo "case 6: a live host with the restore closed ignores a later copy"
fresh true; seed_secrets; offer_copy S1
rc="$(run)"; settings false; offer_copy S2; : > "$DOCKER_LOG"
rc="$(run)"
[ "$rc" = 0 ] && says "refused" && [ "$(stamp)" = S1 ] && started && ! grep -q dropdb "$DOCKER_LOG" && ok "keeps S1, drops nothing, stack runs" || bad "rc=$rc stamp=$(stamp); $(tail -n 3 "$CASE/out")"

echo "case 7: a restore whose row counts cannot be read"
fresh true; seed_secrets; offer_copy S1
rc="$(FAIL_COUNTS=1 run)"
[ "$rc" = 1 ] && says "could not read the restored copy's row counts" && ! started && [ -z "$(stamp)" ] && ok "exit 1, no marker, stack not started" || bad "rc=$rc; $(tail -n 3 "$CASE/out")"

echo "case 8: a hold keeps the stack as it is, and releasing it converges again"
fresh true; seed_secrets; offer_copy S1
rc="$(run)"; echo "return to lab" > "$AUTHENTIK_DIR/state/HOLD"; : > "$DOCKER_LOG"
rc="$(run)"
[ "$rc" = 0 ] && says "held:" && ! started && [ "$(jq -r .phase "$FAKE_S3/backups/status.json")" = held ] && ok "held: exit 0, stack not converged, status says held" || bad "rc=$rc; $(tail -n 2 "$CASE/out")"
rm "$AUTHENTIK_DIR/state/HOLD"
rc="$(run)"
[ "$rc" = 0 ] && started && ok "released: the stack converges again" || bad "rc=$rc; $(tail -n 2 "$CASE/out")"

ver()      { cat "$AUTHENTIK_DIR/state/version" 2>/dev/null || true; }
disk_tag() { sed -n 's#.*goauthentik/server:##p' "$AUTHENTIK_DIR/docker-compose.yml" | head -n 1; }
phase()    { jq -r .phase "$FAKE_S3/backups/status.json"; }
live()     { fresh false; seed_secrets; settings true; offer_copy S1; run > /dev/null; settings false; : > "$DOCKER_LOG"; }

echo "case 9: a host from before the version file records the tag that runs"
live
[ "$(ver)" = 2024.12.5 ] && [ "$(disk_tag)" = 2024.12.5 ] && [ "$(jq -r .version "$FAKE_S3/backups/status.json")" = 2024.12.5 ] && ok "state/version, the compose file and status.json all name 2024.12.5" || bad "ver=$(ver) disk=$(disk_tag)"
rm "$AUTHENTIK_DIR/state/version"; TARGET=2025.2.4; UPATH=2025.2.4; settings false
rc="$(NO_CONTAINER=1 run)"
[ "$rc" = 1 ] && says "version that wrote this database is unknown" && ! grep -q pg_dump "$DOCKER_LOG" && ! started && ok "a restored host with no version file and no container stops, and guesses nothing" || bad "rc=$rc; $(tail -n 2 "$CASE/out")"

echo "case 10: two hops, one per run"
live; TARGET=2025.4.4; UPATH="2025.2.4 2025.4.4"; settings false
rc="$(run)"
[ "$rc" = 0 ] && [ "$(ver)" = 2025.2.4 ] && [ "$(disk_tag)" = 2025.2.4 ] && [ "$(phase)" = upgrading ] && [ -s "$FAKE_S3/backups/upgrade/from-2024.12.5-to-2025.2.4.dump" ] && ok "run 1 takes one hop to 2025.2.4, with the dump in the bucket" || bad "rc=$rc ver=$(ver); $(tail -n 3 "$CASE/out")"
stop_line="$(grep -n 'stop server worker' "$DOCKER_LOG" | head -n 1 | cut -d: -f1)"; dump_line="$(grep -n pg_dump "$DOCKER_LOG" | head -n 1 | cut -d: -f1)"; pull_line="$(grep -n ' pull ' "$DOCKER_LOG" | head -n 1 | cut -d: -f1)"
[ "$pull_line" -lt "$stop_line" ] && [ "$stop_line" -lt "$dump_line" ] && grep -A1 pg_dump "$DOCKER_LOG" | grep -q 'tag=2024.12.5' && ok "the pull comes before the stop, and the dump runs stopped, on the old tag" || bad "pull=$pull_line stop=$stop_line dump=$dump_line"
rc="$(run)"
[ "$rc" = 0 ] && [ "$(ver)" = 2025.4.4 ] && [ -s "$FAKE_S3/backups/upgrade/from-2025.2.4-to-2025.4.4.dump" ] && ok "run 2 takes the second hop" || bad "rc=$rc ver=$(ver); $(tail -n 3 "$CASE/out")"
: > "$DOCKER_LOG"; rc="$(run)"
[ "$rc" = 0 ] && [ "$(phase)" = ok ] && ! grep -q pg_dump "$DOCKER_LOG" && ! grep -q 'stop server worker' "$DOCKER_LOG" && started && ok "run 3 is at the target: phase ok, nothing stopped or dumped" || bad "rc=$rc phase=$(phase)"

echo "case 11: a hop that does not come up healthy is put back"
live; TARGET=2025.4.4; UPATH="2025.2.4 2025.4.4"; settings false
rc="$(FAIL_UP_TAG=2025.2.4 run)"
[ "$rc" = 1 ] && [ "$(ver)" = 2024.12.5 ] && [ "$(disk_tag)" = 2024.12.5 ] && grep -q pg_restore "$DOCKER_LOG" && grep -A1 pg_restore "$DOCKER_LOG" | grep -q 'tag=2024.12.5' && [ "$(cat "$AUTHENTIK_DIR/state/upgrade-blocked")" = 2025.2.4 ] && started && says "put back" && ok "exit 1, the old database restored on the old tag, the stack started at 2024.12.5" || bad "rc=$rc ver=$(ver) disk=$(disk_tag); $(tail -n 3 "$CASE/out")"
: > "$DOCKER_LOG"; rc="$(run)"
[ "$rc" = 1 ] && says "failed earlier" && ! grep -q pg_dump "$DOCKER_LOG" && ! grep -q 'stop server worker' "$DOCKER_LOG" && started && [ "$(ver)" = 2024.12.5 ] && ok "the next run does not try again: exit 1, nothing stopped, 2024.12.5 runs" || bad "rc=$rc; $(tail -n 3 "$CASE/out")"
rm "$AUTHENTIK_DIR/state/upgrade-blocked"; rc="$(run)"
[ "$rc" = 0 ] && [ "$(ver)" = 2025.2.4 ] && ok "removing the marker lets the hop run" || bad "rc=$rc ver=$(ver)"

echo "case 12: a path that skips, a downgrade, a failed pull, a small dump"
live; TARGET=2025.4.4; UPATH=""; settings false
rc="$(run)"
[ "$rc" = 1 ] && says "does not lead from 2024.12.5 to 2025.4.4" && ! grep -q 'stop server worker' "$DOCKER_LOG" && [ "$(disk_tag)" = 2024.12.5 ] && started && ok "no path: exit 1, nothing stopped, 2024.12.5 keeps running" || bad "rc=$rc; $(tail -n 3 "$CASE/out")"
live; TARGET=2024.10.1; UPATH=2024.10.1; settings false
rc="$(run)"
[ "$rc" = 1 ] && says "cannot downgrade" && ! grep -q 'stop server worker' "$DOCKER_LOG" && [ "$(disk_tag)" = 2024.12.5 ] && ok "downgrade: exit 1, nothing stopped" || bad "rc=$rc; $(tail -n 3 "$CASE/out")"
live; TARGET=2025.2.4; UPATH=2025.2.4; settings false
rc="$(FAIL_PULL=1 run)"
[ "$rc" = 1 ] && says "Nothing was stopped" && ! grep -q 'stop server worker' "$DOCKER_LOG" && [ "$(disk_tag)" = 2024.12.5 ] && [ "$(ver)" = 2024.12.5 ] && ok "failed pull: exit 1, nothing stopped, the compose file is back at 2024.12.5" || bad "rc=$rc disk=$(disk_tag); $(tail -n 3 "$CASE/out")"
: > "$DOCKER_LOG"; rc="$(SMALL_DUMP=1 run)"
[ "$rc" = 1 ] && says "the hop does not start" && [ "$(ver)" = 2024.12.5 ] && [ "$(disk_tag)" = 2024.12.5 ] && started && ! grep -q pg_restore "$DOCKER_LOG" && ok "small dump: exit 1, the hop does not start, 2024.12.5 started again" || bad "rc=$rc; $(tail -n 3 "$CASE/out")"
: > "$DOCKER_LOG"; rc="$(run)"
[ "$rc" = 1 ] && says "failed earlier" && ! grep -q 'stop server worker' "$DOCKER_LOG" && started && ok "after a failed dump the next run does not stop sign-in again" || bad "rc=$rc; $(tail -n 3 "$CASE/out")"

echo "case 14: a hop that was cut off"
live; TARGET=2025.2.4; UPATH=2025.2.4; settings false
echo 2025.2.4 > "$AUTHENTIK_DIR/state/upgrade-inflight"; head -c 200000 /dev/zero > "$AUTHENTIK_DIR/state/upgrade-pre-2025.2.4.dump"
rc="$(run)"
[ "$rc" = 1 ] && says "was cut off" && grep -q pg_restore "$DOCKER_LOG" && grep -A1 pg_restore "$DOCKER_LOG" | grep -q 'tag=2024.12.5' && [ ! -e "$AUTHENTIK_DIR/state/upgrade-inflight" ] && [ "$(cat "$AUTHENTIK_DIR/state/upgrade-blocked")" = 2025.2.4 ] && [ "$(ver)" = 2024.12.5 ] && started && ok "the old database is put back on the old tag, and the hop is blocked" || bad "rc=$rc; $(tail -n 3 "$CASE/out")"
live; TARGET=2025.2.4; UPATH=2025.2.4; settings false
echo 2025.2.4 > "$AUTHENTIK_DIR/state/upgrade-inflight"
rc="$(run)"
[ "$rc" = 1 ] && says "cannot be put back" && ! started && ! grep -q dropdb "$DOCKER_LOG" && ok "cut off with no dump: the stack stays down and nothing is dropped" || bad "rc=$rc; $(tail -n 3 "$CASE/out")"
live; TARGET=2025.2.4; UPATH=2025.2.4; settings false
echo 2025.2.4 > "$AUTHENTIK_DIR/state/version"; echo 2025.2.4 > "$AUTHENTIK_DIR/state/upgrade-inflight"; echo 2025.2.4 > "$AUTHENTIK_DIR/state/upgrade-blocked"
rc="$(run)"
[ "$rc" = 0 ] && [ "$(phase)" = ok ] && ! grep -q pg_restore "$DOCKER_LOG" && [ ! -e "$AUTHENTIK_DIR/state/upgrade-inflight" ] && [ ! -e "$AUTHENTIK_DIR/state/upgrade-blocked" ] && ok "a hop that finished before its cleanup is left alone, and the markers go" || bad "rc=$rc; $(tail -n 3 "$CASE/out")"

echo "case 13: a copy from the lab is refused between versions"
live; TARGET=2025.2.4; UPATH=2025.2.4; settings true; offer_copy S2
rc="$(FAIL_PULL=1 run)"
says "between versions" && [ "$(stamp)" = S1 ] && ! grep -q dropdb "$DOCKER_LOG" && ok "the copy is refused and nothing is dropped" || bad "rc=$rc stamp=$(stamp); $(tail -n 3 "$CASE/out")"

echo "case 15: a changed script runs at once"
live; printf '#!/bin/bash\necho "authentik-sync: the new script ran"\n' > "$FAKE_S3/config/authentik-sync.sh"
rc="$(run)"
[ "$rc" = 0 ] && says "the new script ran" && ! started && ok "the new script replaces this run before it acts" || bad "rc=$rc; $(tail -n 3 "$CASE/out")"

echo "case 16: the host reports on itself"
live; rc="$(run)"
R="$FAKE_S3/backups/report.txt"
[ "$rc" = 0 ] && grep -q '^version=2024.12.5$' "$R" && grep -q '^target_version=2024.12.5$' "$R" && grep -q '^duplicate_group_names=' "$R" && grep -q '^tailscale_joined=no$' "$R" && [ "$(grep -c . "$R")" -ge 20 ] && ok "backups/report.txt holds $(grep -c . "$R") lines, with the version that runs" || bad "rc=$rc; $(head -n 5 "$R" 2>/dev/null)"
! grep -q 'fake' "$R" && ok "no value from .env or the tunnel token is in the report" || bad "the report holds a secret value"

echo "test-authentik-sync: $PASS passed, $FAIL failed, across 16 cases."
[ "$FAIL" -eq 0 ] && [ "$PASS" -eq 35 ] || { echo "FAIL: expected 35 checks to pass."; exit 1; }
