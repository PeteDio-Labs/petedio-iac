#!/usr/bin/env bash
# mint-root-change-token.sh — turn the root token into a short-lived child that names its change
# (PET-1060), so every root request in Vault's audit log traces to a change ID and a PET item.
#
# A host step that needs root runs THIS first, with the root token, and then works with the child.
# The child carries the root policy, so it does what root does, for at most 30 minutes (60 at
# most), and Vault records its metadata `chg` and `pet` on every request. The watch
# (vault-audit-watch) records those requests with the ID instead of paging, but only when
# vault_audit_watch_root_changes declares the same ID, address and hours. A raw root token pages.
#
#   bash scripts/mint-root-change-token.sh CHG-0002 PET-1070 [ttl]   # ttl: 30m default, 5m to 60m
#   bash scripts/mint-root-change-token.sh --check CHG-0002 PET-1070   # read only: does the saved token match?
#
# It prints no token. It writes the child to ~/.vault-token-root-change, mode 0600, and leaves
# ~/.vault-token alone. Use it with: VAULT_TOKEN="$(cat ~/.vault-token-root-change)" <the step>.
# FAILS CLOSED. It exits non-zero unless the child looks up with the given chg and pet and a ttl.
set -uo pipefail
set +x

FILE="${ROOT_CHANGE_TOKEN_FILE:-$HOME/.vault-token-root-change}"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export VAULT_CACERT="${VAULT_CACERT:-$SCRIPT_DIR/../environments/homelab/vault-ca.crt}"

die() { printf 'ABORT: %s\n' "$*" >&2; exit 1; }
for t in vault jq; do command -v "$t" >/dev/null || die "$t not in PATH"; done

# check <chg> <pet> <max-seconds>: the saved token must carry the root policy and exactly these
# chg and pet values, and a ttl above 0 and at most max-seconds.
check() {
  local chg="$1" pet="$2" max="$3" info
  [ -s "$FILE" ] || die "no token file at $FILE"
  info="$(VAULT_TOKEN="$(cat "$FILE")" vault token lookup -format=json 2>/dev/null)" \
    || die "the saved token does not look up (expired or revoked)"
  printf '%s' "$info" | jq -r '"checked: chg=\(.data.meta.chg // "none") pet=\(.data.meta.pet // "none") policies=\(.data.policies|join(",")) ttl=\(.data.ttl)s"'
  printf '%s' "$info" | jq -e --arg chg "$chg" --arg pet "$pet" --argjson max "$max" \
    '(.data.meta.chg == $chg) and (.data.meta.pet == $pet) and (.data.policies | index("root") != null) and (.data.ttl | type == "number" and . > 0 and . <= $max)' >/dev/null \
    || die "the saved token does not match chg=$chg pet=$pet with the root policy and a ttl of 1 to $max seconds"
}

if [ "${1:-}" = "--check" ]; then
  [ $# -eq 3 ] || die "usage: $0 --check CHG-nnnn PET-n  (the IDs the step declared)"
  check "$2" "$3" 3600; exit 0
fi

chg="${1:-}"; pet="${2:-}"; ttl="${3:-30m}"
printf '%s' "$chg" | grep -Eq '^CHG-[0-9]{4,}$' || die "usage: $0 CHG-nnnn PET-n [ttl]  (the change ID comes from petedio-pm, scripts/change.py)"
printf '%s' "$pet" | grep -Eq '^PET-[0-9]+$' || die "the PET key must look like PET-1070"
printf '%s' "$ttl" | grep -Eq '^([5-9]|[1-5][0-9]|60)m$' || die "ttl must be 5m to 60m, got '$ttl'"

umask 077
tmp="$(mktemp "$FILE.XXXXXX")" || die "cannot create a file beside $FILE"
trap 'rm -f "$tmp"' EXIT
vault token create -orphan -policy=root -ttl="$ttl" -explicit-max-ttl="$ttl" \
  -display-name="$chg-$pet" -metadata="chg=$chg" -metadata="pet=$pet" -field=token > "$tmp" 2>/dev/null \
  || die "the token create was refused. Your token cannot create a root child."
mv "$tmp" "$FILE"; trap - EXIT
chmod 600 "$FILE"
echo "wrote $FILE (mode 600); ~/.vault-token is unchanged"
check "$chg" "$pet" $(( ${ttl%m} * 60 ))
