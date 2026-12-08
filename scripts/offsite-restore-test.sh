#!/usr/bin/env bash
# offsite-restore-test.sh — prove the offsite copy restores, from outside the lab.
# Run from the Mac with the admin AWS profile (the lab's write-only key cannot read). Read-only on AWS.
#
# Plane's dump needs Docker: it restores into postgres:<major of the pg_dump that wrote it>.
# For each of plane-db, plane-files and tfstate it reads status/<name>.json, downloads the object that
# file names, and checks:
#   * the copy is under MAX_AGE_HOURS old (a stale copy fails; silence is not a pass)
#   * the downloaded sha256 and size equal what the lab host recorded when it sent the object
#   * plane-db: `pg_restore -l` lists the dump, then it restores with --exit-on-error into a scratch
#     Postgres of the same major and counts the rows of the issue table
#   * plane-files: the archive lists, and its object count equals the host's count
#   * tfstate: every *.tfstate in the archive parses as JSON with a serial and a resource list
# It prints what it examined and exits 1 on any miss. Nothing is written to the lab.
#
#   ./scripts/offsite-restore-test.sh --profile <profile> [--max-age-hours 36]
set -euo pipefail
PROFILE=""; MAX_AGE_HOURS=36
while [ $# -gt 0 ]; do
  case "$1" in
    --profile) PROFILE="${2:?}"; shift 2 ;;
    --max-age-hours) MAX_AGE_HOURS="${2:?}"; shift 2 ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
[ -n "$PROFILE" ] || { echo "ABORT: pass --profile." >&2; exit 2; }
ACCT=847547470418; BUCKET="petedio-offsite-backup-$ACCT"; REGION=us-east-2
for t in aws jq tar zstd; do command -v "$t" >/dev/null || { echo "ABORT: $t not in PATH." >&2; exit 1; }; done
aws_(){ aws --profile "$PROFILE" --region "$REGION" --no-cli-pager "$@"; }
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"; [ -z "${CID:-}" ] || docker rm -f "$CID" >/dev/null 2>&1 || true' EXIT
FAILS=0; CHECKS=0
ok(){ CHECKS=$((CHECKS+1)); echo "  ok: $*"; }
bad(){ CHECKS=$((CHECKS+1)); FAILS=$((FAILS+1)); echo "  FAIL: $*"; }

[ "$(aws_ sts get-caller-identity --query Account --output text 2>/dev/null)" = "$ACCT" ] || { echo "ABORT: profile is not account $ACCT." >&2; exit 1; }
NOW="$(date -u +%s)"
for NAME in plane-db plane-files tfstate; do
  echo "== $NAME =="
  if ! aws_ s3api get-object --bucket "$BUCKET" --key "status/$NAME.json" "$TMP/$NAME.status" >/dev/null 2>"$TMP/err"; then bad "status/$NAME.json unreadable: $(head -c 150 "$TMP/err")"; continue; fi
  KEY="$(jq -r .key "$TMP/$NAME.status")"; TAKEN="$(jq -r .taken "$TMP/$NAME.status")"; WSUM="$(jq -r .sha256 "$TMP/$NAME.status")"
  WSIZE="$(jq -r .size "$TMP/$NAME.status")"; WCOUNT="$(jq -r .count "$TMP/$NAME.status")"
  T="$(date -u -d "${TAKEN:0:4}-${TAKEN:4:2}-${TAKEN:6:2} ${TAKEN:9:2}:${TAKEN:11:2}:${TAKEN:13:2}" +%s 2>/dev/null || date -u -j -f '%Y%m%dT%H%M%SZ' "$TAKEN" +%s)"
  AGE_H=$(( (NOW - T) / 3600 ))
  [ "$AGE_H" -le "$MAX_AGE_HOURS" ] && ok "taken $TAKEN, $AGE_H h old" || bad "taken $TAKEN, $AGE_H h old, limit $MAX_AGE_HOURS"
  FILE="$TMP/$(basename "$KEY")"
  aws_ s3api get-object --bucket "$BUCKET" --key "$KEY" "$FILE" >/dev/null 2>"$TMP/err" || { bad "cannot download $KEY: $(head -c 150 "$TMP/err")"; continue; }
  GSUM="$(shasum -a 256 "$FILE" | cut -d' ' -f1)"; GSIZE="$(wc -c < "$FILE" | tr -d ' ')"
  [ "$GSUM" = "$WSUM" ] && [ "$GSIZE" = "$WSIZE" ] && ok "downloaded $GSIZE bytes, sha256 equals what the host sent" || bad "sha256 or size differs from the host's record"
  case "$NAME" in
    plane-db)
      # The scratch Postgres and its pg_restore must match the major that wrote the dump, because a
      # newer archive format does not open in an older pg_restore. The host records its pg_dump major.
      PGMAJ="$(jq -r '.pg_major // empty' "$TMP/$NAME.status")"
      case "$PGMAJ" in ''|*[!0-9]*) bad "status/plane-db.json records no pg_dump major, so the restore client cannot be chosen"; continue ;; esac
      echo "  dump written by pg_dump $PGMAJ"
      command -v docker >/dev/null && docker info >/dev/null 2>&1 || { bad "Docker is not running, and the restore needs postgres:$PGMAJ. Start Docker and run again."; continue; }
      CID="$(docker run -d -e POSTGRES_PASSWORD=scratch -e POSTGRES_DB=plane "postgres:$PGMAJ")"
      READY=0
      for i in $(seq 1 60); do docker exec "$CID" pg_isready -U postgres -d plane >/dev/null 2>&1 && { READY=1; break; }; sleep 1; done
      [ "$READY" -eq 1 ] || { bad "scratch postgres:$PGMAJ did not start"; docker rm -f "$CID" >/dev/null; CID=""; continue; }
      docker cp "$FILE" "$CID:/tmp/p.dump"
      N="$(docker exec "$CID" pg_restore -l /tmp/p.dump 2>"$TMP/list.err" | grep -c 'TABLE DATA' || true)"
      [ "$N" -gt 0 ] && ok "pg_restore $PGMAJ lists $N table-data entries (host counted $WCOUNT public tables)" || bad "pg_restore lists no table data: $(head -c 150 "$TMP/list.err")"
      # --exit-on-error: any SQL error is a failed restore. --no-owner --no-acl drop the production
      # roles, the one known difference between the lab and a scratch server.
      if docker exec "$CID" pg_restore -U postgres -d plane --no-owner --no-acl --exit-on-error /tmp/p.dump >/dev/null 2>"$TMP/restore.err"; then
        ok "pg_restore finished with no error"
      else
        bad "pg_restore failed: $(head -c 300 "$TMP/restore.err")"
      fi
      R="$(docker exec "$CID" psql -U postgres -d plane -At -c "select count(*) from information_schema.tables where table_schema='public'" 2>/dev/null || echo 0)"
      I="$(docker exec "$CID" psql -U postgres -d plane -At -c "select count(*) from issues" 2>/dev/null || echo -1)"
      [ "$R" -ge "$WCOUNT" ] && [ "$I" -gt 0 ] && ok "scratch restore: $R tables, $I rows in issues" || bad "scratch restore: $R tables (host $WCOUNT), issues rows $I"
      docker rm -f "$CID" >/dev/null; CID="" ;;
    plane-files)
      N="$(zstd -dc "$FILE" | tar -tf - | grep -vc '/$' || true)"
      [ "$N" = "$WCOUNT" ] && ok "archive holds $N files, equal to the host's $WCOUNT objects" || bad "archive holds $N files, host sent $WCOUNT" ;;
    tfstate)
      mkdir -p "$TMP/tf"; zstd -dc "$FILE" | tar -C "$TMP/tf" -xf -
      S=0; BADS=0
      while IFS= read -r f; do
        jq -e '.serial != null and (.resources|type=="array")' "$f" >/dev/null 2>&1 && S=$((S+1)) || BADS=$((BADS+1))
      done < <(find "$TMP/tf" -name '*.tfstate' -type f)
      [ "$S" -gt 0 ] && [ "$BADS" -eq 0 ] && ok "$S state files parse with a serial and a resource list" || bad "$S state files parse, $BADS do not"
      jq -r '"    " + (input_filename|split("/")|last) + ": serial " + (.serial|tostring) + ", " + (.resources|length|tostring) + " resources"' $(find "$TMP/tf" -name '*.tfstate' -type f) | head -20 ;;
  esac
done
echo
echo "Examined 3 backups, $CHECKS checks, $FAILS failed."
[ "$FAILS" -eq 0 ] || exit 1
