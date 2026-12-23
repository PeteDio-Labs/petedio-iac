#!/usr/bin/env bash
# test-offsite-backup-latest.sh: run roles/offsite-backup/files/offsite-backup.sh offline against a
# stub curl, for the `latest` source and the Content-MD5 header that S3 Object Lock requires
# (PET-1259). The stub refuses a PUT whose Content-MD5 is missing or wrong, as S3 does.
set -uo pipefail
umask 077  # the fake key file is still a key file
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$ROOT/ansible/roles/offsite-backup/files/offsite-backup.sh"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
ran=0 failed=0
check() { ran=$((ran + 1)); if [ "$1" = 0 ]; then echo "ok   $2"; else echo "FAIL $2"; failed=$((failed + 1)); fi; }

mkdir -p "$T/bin" "$T/etc" "$T/snaps" "$T/stage"
cat > "$T/bin/curl" <<'STUB'
#!/usr/bin/env bash
# Stub S3: read the upload file and the Content-MD5 header, answer like S3 with Object Lock on.
up="" hdr="" md5h="" out="" mt=""
while [ $# -gt 0 ]; do
  case "$1" in
    --upload-file) up="$2"; shift ;;
    -D) hdr="$2"; shift ;;
    -o) out="$2"; shift ;;
    --max-time) mt="$2"; shift ;;
    -H) case "$2" in Content-MD5:*) md5h="${2#Content-MD5: }" ;; esac; shift ;;
    -K) cat > /dev/null ;;
  esac
  shift
done
want="$(openssl dgst -md5 -binary "$up" | base64)"
echo "PUT $(basename "$up") md5=${md5h:-none} max=$mt" >> "$STUB_LOG"
if [ "$md5h" != "$want" ]; then printf '400'; exit 0; fi
[ -z "$hdr" ] || printf 'ETag: "%s"\r\nx-amz-server-side-encryption: AES256\r\n' "$(md5sum "$up" | cut -d' ' -f1)" > "$hdr"
printf '200'
STUB
# The latest source never compresses, but the script checks for zstd up front; a stub satisfies it.
printf '#!/bin/sh\nexit 1\n' > "$T/bin/zstd"
chmod +x "$T/bin/curl" "$T/bin/zstd"
sed -e "s#^CONF=.*#CONF=\"\${1:-$T/etc/config.env}\"#" -e "s#^KEYF=.*#KEYF=$T/etc/aws.env#" "$SRC" > "$T/run.sh"
printf 'AWS_ACCESS_KEY_ID=AKIATEST\nAWS_SECRET_ACCESS_KEY=test\n' > "$T/etc/aws.env"
conf() { printf 'SOURCE=latest\nNAME=vault-snapshot\nBUCKET=b\nREGION=us-east-2\nSTAGE_DIR=%s\nLATEST_DIR=%s\nLATEST_GLOB=vault-*.snap\nLATEST_MAX_AGE_H=26\n' "$T/stage" "$T/snaps" > "$T/etc/config.env"; }
go() { : > "$T/log"; STUB_LOG="$T/log" PATH="$T/bin:$PATH" bash "$T/run.sh" > "$T/out" 2>&1; rc=$?; [ -z "${DEBUG:-}" ] || cat "$T/out" >&2; return $rc; }
conf

go; rc=$?
[ $rc -ne 0 ] && grep -q 'holds no file matching' "$T/out"; check $? "an empty snapshot directory fails and says so"

head -c 4096 /dev/urandom > "$T/snaps/vault-old.snap"; touch -d '3 days ago' "$T/snaps/vault-old.snap"
go; rc=$?
[ $rc -ne 0 ] && grep -q 'over 26h' "$T/out"; check $? "a newest snapshot older than 26 hours fails as stale"

head -c 70000 /dev/urandom > "$T/snaps/vault-new.snap"; touch -d '1 hour ago' "$T/snaps/vault-new.snap"
head -c 100 /dev/urandom > "$T/snaps/vault-writing.snap"   # modified now: may still be open
echo junk > "$T/snaps/other.txt"
go; rc=$?
[ $rc -eq 0 ] && grep -q 'sending vault-new.snap' "$T/out" && grep -q 'read 3 files matching' "$T/out"; check $? "the newest finished snapshot is sent, one written in the last 10 minutes is skipped, and the run says how many it read"
grep -q 'ok: vault-snapshot/vault-snapshot-.*\.snap, 70000 bytes' "$T/out"; check $? "the object keeps its .snap name under the vault-snapshot prefix"
nomd5="$(grep -c 'md5=none' "$T/log")"; puts="$(grep -c '^PUT ' "$T/log")"
md5_ok() { [ "$1" = 0 ] && [ "$2" = 2 ]; }
md5_ok "$nomd5" "$puts"; check $? "both PUTs, backup and status, carry a correct Content-MD5"

[ -z "$(ls -A "$T/stage")" ]; check $? "the file is sent in place, with no copy left in the staging directory"

# A vzdump archive, through a second instance's config passed as the first argument.
mkdir -p "$T/dump"
head -c 50000 /dev/urandom > "$T/dump/vzdump-lxc-231-2026_12_20-03_15_02.tar.zst"; touch -d '3 days ago' "$T/dump/vzdump-lxc-231-2026_12_20-03_15_02.tar.zst"
head -c 60000 /dev/urandom > "$T/dump/vzdump-lxc-231-2026_12_23-03_15_02.tar.zst"; touch -d '2 hours ago' "$T/dump/vzdump-lxc-231-2026_12_23-03_15_02.tar.zst"
head -c 10 /dev/urandom > "$T/dump/vzdump-lxc-2310-2026_12_23-04_00_00.tar.zst"; touch -d '1 hour ago' "$T/dump/vzdump-lxc-2310-2026_12_23-04_00_00.tar.zst"
printf 'SOURCE=latest\nNAME=vzdump-231\nBUCKET=b\nREGION=us-east-2\nSTAGE_DIR=%s\nLATEST_DIR=%s\nLATEST_GLOB=vzdump-lxc-231-*.tar.zst\nLATEST_MAX_AGE_H=26\nMAX_TIME_S=7200\n' "$T/stage" "$T/dump" > "$T/etc/config-vzdump-231.env"
: > "$T/log"; STUB_LOG="$T/log" PATH="$T/bin:$PATH" bash "$T/run.sh" "$T/etc/config-vzdump-231.env" > "$T/out" 2>&1; rc=$?
[ $rc -eq 0 ] && grep -q 'ok: vzdump-231/vzdump-231-.*\.tar\.zst, 60000 bytes' "$T/out"; check $? "an instance config sends the newest archive of its own guest only, keeping .tar.zst"
grep -q 'max=7200' "$T/log"; check $? "MAX_TIME_S from the config reaches curl"

echo "offsite-backup latest tests: ran $ran checks, $failed failed"
[ "$ran" -gt 0 ] && [ "$failed" -eq 0 ]
