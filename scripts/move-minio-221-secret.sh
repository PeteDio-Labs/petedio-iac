#!/usr/bin/env bash
# move-minio-221-secret.sh — move ~/petedio/.secrets/minio-221.txt off the Mac's disk (PET-918).
#
# The .221 MinIO root credential belongs in Vault at kv/iac/minio-root. This script proves Vault
# holds the same values as the file, writes them first when the path is absent, and only then
# deletes the file. A dry run changes nothing. It never prints a value.
#
# It stops, and keeps the file, when:
#   - Vault holds different values (decide which is right, then rerun);
#   - the file holds lines other than the root user and password, unless you pass --discard-other-lines.
#
#   VAULT_TOKEN="$(cat ~/.vault-token-root-change)" ./scripts/move-minio-221-secret.sh          # dry run
#   VAULT_TOKEN="$(cat ~/.vault-token-root-change)" ./scripts/move-minio-221-secret.sh --apply
set -euo pipefail
set +x
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$SCRIPT_DIR/../environments/homelab/vault-ca.crt}"
FILE="${MINIO_CREDS_FILE:-$HOME/petedio/.secrets/minio-221.txt}"
P="kv/iac/minio-root"
APPLY=0; DISCARD=0
for a in "$@"; do
  case "$a" in
    --apply) APPLY=1 ;;
    --discard-other-lines) DISCARD=1 ;;
    *) echo "unknown argument: $a" >&2; exit 2 ;;
  esac
done
die() { echo "FAIL: $*" >&2; exit 1; }

for t in vault python3; do command -v "$t" >/dev/null || die "$t not in PATH"; done
if [ ! -f "$FILE" ]; then echo "nothing to do: $FILE does not exist"; exit 0; fi
[ -n "${VAULT_TOKEN:-}" ] || die "set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh CHG-0017 PET-918"
vault token lookup >/dev/null 2>&1 || die "the Vault token is invalid, or Vault is sealed. Run scripts/pet-secrets doctor."

U="$(python3 -I "$SCRIPT_DIR/minio-cred.py" "$FILE" ROOT_USER)" || die "no ROOT_USER line in $FILE"
W="$(python3 -I "$SCRIPT_DIR/minio-cred.py" "$FILE" ROOT_PASSWORD)" || die "no ROOT_PASSWORD line in $FILE"
[ -n "$U" ] && [ -n "$W" ] || die "an empty value in $FILE"

# minio-cred.py reads only the first match, so a second line would be deleted without a comparison.
for k in '[Uu][Ss][Ee][Rr]' '[Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd]'; do
  c="$(grep -cE "^[[:space:]]*(export[[:space:]]+)?([Mm][Ii][Nn][Ii][Oo]_)?[Rr][Oo][Oo][Tt]_${k}[[:space:]]*[=:]" "$FILE" || true)"
  [ "$c" -le 1 ] || die "$FILE has $c root user or password lines for one key. Keep the right one, then rerun. The file is kept."
done

# Line numbers only: any other line can hold a secret.
others="$(grep -nvE '^[[:space:]]*(#.*)?$|^[[:space:]]*(export[[:space:]]+)?([Mm][Ii][Nn][Ii][Oo]_)?[Rr][Oo][Oo][Tt]_([Uu][Ss][Ee][Rr]|[Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd])[[:space:]]*[=:]' "$FILE" | cut -d: -f1 | tr '\n' ' ' || true)"

# vault_field NAME -> value on stdout; fails on any error.
vault_field() { vault kv get -field="$1" "$P" 2>/dev/null; }
if vault kv get -format=json "$P" >/dev/null 2>&1; then
  present=1
else
  err="$(vault kv metadata get "$P" 2>&1 >/dev/null)" && die "$P has metadata, but its data cannot be read"
  case "$err" in *"No value found at "*) present=0 ;; *) die "cannot read $P" ;; esac
fi

if [ "$present" = 1 ]; then
  [ "$(vault_field root_user)" = "$U" ] && [ "$(vault_field root_password)" = "$W" ] \
    || die "$P differs from $FILE. Find the right one (scripts/rotate-minio-221-root.sh --check), then rerun. The file is kept."
  echo "match: $P holds the same user and password as the file"
else
  echo "absent: $P"
  if [ "$APPLY" = 1 ]; then
    U="$U" W="$W" python3 -I -c 'import json,os;print(json.dumps({"root_user":os.environ["U"],"root_password":os.environ["W"]}))' \
      | vault kv put -cas=0 "$P" - >/dev/null || die "the write to $P failed. The file is kept."
    [ "$(vault_field root_user)" = "$U" ] && [ "$(vault_field root_password)" = "$W" ] \
      || die "read-back of $P does not match. The file is kept."
    echo "written and read back: $P"
  fi
fi

if [ -n "$others" ] && [ "$DISCARD" != 1 ]; then
  die "$FILE also has other lines (numbers: $others). Move what you need, then pass --discard-other-lines. The file is kept."
fi
if [ "$APPLY" != 1 ]; then echo "dry run: pass --apply to delete $FILE"; exit 0; fi
rm -P "$FILE" 2>/dev/null || rm -f "$FILE"
[ ! -e "$FILE" ] || die "$FILE still exists"
echo "deleted: $FILE. Delete any copy on another machine."
