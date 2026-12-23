#!/usr/bin/env bash
# offsite-backup.sh — send one source to the write-only offsite S3 bucket, then prove it landed.
# Run by offsite-backup[-<instance>].timer. Config: the first argument, default
# /etc/offsite-backup/config.env. Key: /etc/offsite-backup/aws.env (seeded).
#
# SOURCE=pgdump  pg_dump -Fc of $PG_DATABASE as the postgres user. No database credential.
# SOURCE=minio   every object of $MINIO_BUCKET, read with the host's own MinIO root key, into one tar.
# SOURCE=latest  the newest file matching $LATEST_GLOB in $LATEST_DIR: the Vault snapshot, a vzdump archive.
#
# The key may only PutObject. It cannot read the object back, so the proof is the PUT's own checks:
# the payload hash is signed (S3 rejects a body that differs), and S3 returns the stored ETag, which
# for a single-part upload is the MD5 of the body. The script compares that to the local MD5.
# A status object (status/<name>.json) records size, sha256 and object count, so the restore test
# can compare what it downloads with what was sent.
set -euo pipefail
umask 077

# The config path is the first argument, so one host can run several jobs (PET-1259).
CONF="${1:-/etc/offsite-backup/config.env}"
KEYF=/etc/offsite-backup/aws.env
die() { printf 'offsite-backup: ERROR: %s\n' "$*" >&2; exit 1; }
log() { printf 'offsite-backup: %s\n' "$*"; }

[ -r "$CONF" ] || die "$CONF is missing. Run the offsite-backup role."
[ -r "$KEYF" ] || die "$KEYF is missing. Pedro runs scripts/seed-offsite-backup.sh."
# shellcheck disable=SC1090
. "$CONF"
# shellcheck disable=SC1090
. "$KEYF"
: "${SOURCE:?}" "${NAME:?}" "${BUCKET:?}" "${REGION:?}" "${STAGE_DIR:?}" "${AWS_ACCESS_KEY_ID:?}" "${AWS_SECRET_ACCESS_KEY:?}"
for t in curl jq sha256sum md5sum zstd tar; do command -v "$t" >/dev/null || die "$t is not installed."; done

mkdir -p "$STAGE_DIR"
WORK="$(mktemp -d "$STAGE_DIR/run.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

# One signed call to a named endpoint. Keys reach curl on stdin, never argv.
signed() { # $1 key id, $2 secret, $3 region, $4 service; the rest is curl arguments
  local id="$1" sec="$2" reg="$3" svc="$4"; shift 4
  curl -sS --connect-timeout 15 --max-time "${MAX_TIME_S:-1800}" --aws-sigv4 "aws:amz:${reg}:${svc}" -K - "$@" <<CFG
user = "${id}:${sec}"
CFG
}

case "$SOURCE" in
  pgdump)
    command -v pg_dump >/dev/null || die "pg_dump is not installed."
    : "${PG_DATABASE:?}"
    OBJ="$WORK/$NAME-$STAMP.dump"
    ( cd /tmp && runuser -u postgres -- pg_dump -Fc --no-owner "$PG_DATABASE" ) > "$OBJ" || die "pg_dump of $PG_DATABASE failed."
    COUNT="$(runuser -u postgres -- psql -At -d "$PG_DATABASE" -c "select count(*) from information_schema.tables where table_schema='public'")" || die "could not count tables."
    UNIT=tables
    PRODUCER="$(pg_dump --version | sed -n 's/.* \([0-9][0-9]*\)\..*/\1/p;s/.* \([0-9][0-9]*\)$/\1/p' | head -n1)"
    [ -n "$PRODUCER" ] || die "could not read the pg_dump major version."
    ;;
  minio)
    : "${MINIO_BUCKET:?}" "${MINIO_URL:?}" "${MINIO_ENV:?}"
    [ -r "$MINIO_ENV" ] || die "cannot read $MINIO_ENV."
    MUSER="$(sed -n 's/^MINIO_ROOT_USER=//p' "$MINIO_ENV" | tr -d '"' | head -n1)"
    MPASS="$(sed -n 's/^MINIO_ROOT_PASSWORD=//p' "$MINIO_ENV" | tr -d '"' | head -n1)"
    [ -n "$MUSER" ] && [ -n "$MPASS" ] || die "$MINIO_ENV holds no MINIO_ROOT_USER and MINIO_ROOT_PASSWORD."
    mget() { signed "$MUSER" "$MPASS" us-east-1 s3 -fL "$@"; }
    TREE="$WORK/tree"; mkdir -p "$TREE"
    : > "$WORK/keys"
    TOKEN=""
    while :; do
      URL="$MINIO_URL/$MINIO_BUCKET/?list-type=2&encoding-type=url&max-keys=1000"
      [ -z "$TOKEN" ] || URL="$URL&continuation-token=$(printf '%s' "$TOKEN" | jq -sRr @uri)"
      mget "$URL" > "$WORK/page.xml" || die "listing $MINIO_BUCKET failed."
      grep -q '<ListBucketResult' "$WORK/page.xml" || die "listing $MINIO_BUCKET returned no ListBucketResult."
      grep -o '<Key>[^<]*</Key>' "$WORK/page.xml" | sed 's/<Key>//;s/<\/Key>//' >> "$WORK/keys" || true
      TOKEN="$(grep -o '<NextContinuationToken>[^<]*' "$WORK/page.xml" | sed 's/<NextContinuationToken>//;s/&amp;/\&/g' || true)"
      [ -n "$TOKEN" ] || break
    done
    COUNT=0
    while IFS= read -r enc; do
      # encoding-type=url makes S3 percent-encode each key, so XML entities never appear. Decode it.
      k="$(printf '%b' "$(printf '%s' "$enc" | sed 's/+/ /g;s/%\([0-9A-Fa-f][0-9A-Fa-f]\)/\\x\1/g')")"
      case "$k" in */) continue ;; esac   # a folder marker holds no data
      # Refuse, never skip, a key that would write outside the tree: a leading slash or a path
      # component that is exactly "." or "..". A dot inside a name ("report..pdf") is fine.
      case "/$k/" in /*//*|*/./*|*/../*) die "object key '$k' in $MINIO_BUCKET cannot be stored safely. Nothing was backed up." ;; esac
      case "$k" in /*) die "object key '$k' in $MINIO_BUCKET starts with a slash. Nothing was backed up." ;; esac
      mkdir -p "$TREE/$(dirname "$k")"
      encoded="$(printf '%s' "$k" | jq -sRr '@uri' | sed 's/%2F/\//g')"
      mget -o "$TREE/$k" "$MINIO_URL/$MINIO_BUCKET/$encoded" || die "could not read $k from $MINIO_BUCKET."
      COUNT=$((COUNT + 1))
    done < "$WORK/keys"
    if [ "$COUNT" -eq 0 ]; then
      # An empty bucket is a failure unless the host opts in with ALLOW_EMPTY=1. The listing above
      # already succeeded, so a wrong key or a missing bucket never reaches this line.
      [ "${ALLOW_EMPTY:-0}" = 1 ] || die "$MINIO_BUCKET lists no objects, so there is nothing to back up. Set offsite_backup_allow_empty for a bucket that is empty on purpose."
      log "note: $MINIO_BUCKET lists no objects; ALLOW_EMPTY=1, so an empty archive is sent as the record."
    fi
    OBJ="$WORK/$NAME-$STAMP.tar.zst"
    tar -C "$TREE" -cf - . | zstd -q -3 -o "$OBJ" || die "tar or zstd failed."
    rm -rf "$TREE"
    UNIT=objects
    PRODUCER=""
    ;;
  latest)
    # The newest file matching LATEST_GLOB in LATEST_DIR, which another job writes (the Vault
    # snapshot on 223, PET-1259). A newest file older than LATEST_MAX_AGE_H fails the run, because a
    # stale copy sent offsite every day would read as a healthy backup.
    : "${LATEST_DIR:?}" "${LATEST_GLOB:?}" "${LATEST_MAX_AGE_H:?}"
    SRC="$(find "$LATEST_DIR" -maxdepth 1 -type f -name "$LATEST_GLOB" -mmin +10 -printf '%T@ %p\n' 2>/dev/null | sort -rn | head -n1 | cut -d' ' -f2-)"
    [ -n "$SRC" ] || die "$LATEST_DIR holds no file matching $LATEST_GLOB older than 10 minutes, so there is nothing to back up."
    AGE_H=$(( ($(date +%s) - $(stat -c %Y "$SRC")) / 3600 ))
    [ "$AGE_H" -le "$LATEST_MAX_AGE_H" ] || die "the newest file, $(basename "$SRC"), is ${AGE_H}h old, over ${LATEST_MAX_AGE_H}h. The job that writes it has stopped."
    # Send the file in place: a vzdump archive can be gigabytes, and a copy would need that much
    # room in STAGE_DIR. The Vault snapshot job writes straight to its final name, so the search
    # above skips any file modified in the last 10 minutes, which may still be open for writing.
    OBJ="$SRC"
    BASE="$(basename "$SRC")"
    OBJNAME="$NAME-$STAMP.${BASE#*.}"   # keeps a two-part extension such as .tar.zst
    log "read $(find "$LATEST_DIR" -maxdepth 1 -type f -name "$LATEST_GLOB" | wc -l) files matching $LATEST_GLOB; sending $(basename "$SRC") (${AGE_H}h old)."
    COUNT=1
    UNIT=files
    PRODUCER=""
    ;;
  *) die "SOURCE '$SOURCE' is not pgdump, minio or latest." ;;
esac

[ -s "$OBJ" ] || die "the backup file is empty."
SIZE="$(wc -c < "$OBJ" | tr -d ' ')"
SUM="$(sha256sum "$OBJ" | cut -d' ' -f1)"
MD5="$(md5sum "$OBJ" | cut -d' ' -f1)"
# S3 Object Lock refuses a PUT without Content-MD5 (PET-1259): the base64 of the binary digest.
b64md5() { printf '%b' "$(md5sum "$1" | cut -d' ' -f1 | sed 's/../\\x&/g')" | base64; }
[ "$SIZE" -lt 5000000000 ] || die "the backup is $SIZE bytes, over the 5 GB single-PUT limit. Change the script to multipart."

KEY="$NAME/${OBJNAME:-$(basename "$OBJ")}"
HDR="$WORK/headers"
CODE="$(signed "$AWS_ACCESS_KEY_ID" "$AWS_SECRET_ACCESS_KEY" "$REGION" s3 -o /dev/null -D "$HDR" -w '%{http_code}' \
  -H "x-amz-content-sha256: $SUM" -H "Content-MD5: $(b64md5 "$OBJ")" -H 'x-amz-server-side-encryption: AES256' \
  --upload-file "$OBJ" "https://s3.$REGION.amazonaws.com/$BUCKET/$KEY")" || CODE=000
[ "$CODE" = 200 ] || die "upload of $KEY failed (HTTP $CODE)."
ETAG="$(tr -d '\r' < "$HDR" | awk -F': ' 'tolower($1)=="etag"{gsub(/"/,"",$2); print $2}')"
[ "$ETAG" = "$MD5" ] || die "S3 stored ETag '${ETAG:-none}' for $KEY, expected $MD5."
SSE="$(tr -d '\r' < "$HDR" | awk -F': ' 'tolower($1)=="x-amz-server-side-encryption"{print $2}')"
[ "$SSE" = AES256 ] || die "S3 did not report AES256 encryption for $KEY (got '${SSE:-none}')."

jq -n --arg name "$NAME" --arg key "$KEY" --arg taken "$STAMP" --argjson size "$SIZE" --arg sha "$SUM" --argjson count "$COUNT" --arg unit "$UNIT" --arg producer "$PRODUCER" \
  '{name:$name,key:$key,taken:$taken,size:$size,sha256:$sha,count:$count,unit:$unit,pg_major:$producer}' > "$WORK/status.json"
CODE="$(signed "$AWS_ACCESS_KEY_ID" "$AWS_SECRET_ACCESS_KEY" "$REGION" s3 -o /dev/null -w '%{http_code}' \
  -H "x-amz-content-sha256: $(sha256sum "$WORK/status.json" | cut -d' ' -f1)" -H "Content-MD5: $(b64md5 "$WORK/status.json")" -H 'x-amz-server-side-encryption: AES256' \
  --upload-file "$WORK/status.json" "https://s3.$REGION.amazonaws.com/$BUCKET/status/$NAME.json")" || CODE=000
[ "$CODE" = 200 ] || die "upload of status/$NAME.json failed (HTTP $CODE)."

log "ok: $KEY, $SIZE bytes, sha256 $SUM, $COUNT $UNIT, stored ETag matches, AES256 reported"
