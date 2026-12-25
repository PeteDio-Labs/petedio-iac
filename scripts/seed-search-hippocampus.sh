#!/usr/bin/env bash
# seed-search-hippocampus.sh — give search's merge deploy the token that reads Claude's journal (PET-1346).
#
# WHAT IT WRITES. kv/services/search, field `hippocampus_token`: a copy of `token_search` from
# kv/services/hippocampus, the read-only caller. Nothing is typed or prompted for, and no value is
# printed. The other fields of kv/services/search are kept.
#
# WHY A COPY. petedio-search's deploy.yml logs in as `search-cd`, which reads kv/services/search and
# not kv/services/hippocampus. Without the field, each merge deploy leaves the journal source off.
#
# THE ORDER:
#   1. this script
#   2. run petedio-search's `deploy` workflow on main (or merge anything there)
#
# Usage:
#   ./scripts/seed-search-hippocampus.sh            # write the field when it is absent
#   ./scripts/seed-search-hippocampus.sh --rotate   # copy the current token again
set -euo pipefail
set +x   # a trace would print the token
umask 077

ROTATE=0
for arg in "$@"; do
  case "$arg" in
    --rotate) ROTATE=1 ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$arg" >&2; exit 2 ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC_KV="kv/services/hippocampus"
DST_KV="kv/services/search"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

die(){ printf 'ABORT: %s\n' "$*" >&2; exit 1; }
for t in vault python3; do command -v "$t" >/dev/null || die "$t not in PATH."; done

if [ -z "${VAULT_TOKEN:-}" ] && command -v security >/dev/null; then
  if [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
    VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
  else
    echo "PET-1060: scripts no longer read the saved root token from the Keychain by default. Set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh, or set VAULT_ALLOW_KEYCHAIN_ROOT=1 for this run." >&2
  fi
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no VAULT_TOKEN. Export one, then run this again."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "the Vault token is invalid, or Vault is sealed. Run scripts/pet-secrets doctor."

# A failed read is an abort, never "absent": both paths must exist already.
SRC="$(vault kv get -format=json "$SRC_KV")" || die "cannot read $SRC_KV. Run scripts/seed-hippocampus-vault.sh add-search first."
DST="$(vault kv get -format=json "$DST_KV")" || die "cannot read $DST_KV."

# field JSON NAME, names JSON, version JSON. Values return into variables only.
field(){ SNAP="$1" python3 -c 'import json,os,sys; print((json.loads(os.environ["SNAP"])["data"].get("data") or {}).get(sys.argv[1], ""))' "$2"; }
names(){ SNAP="$1" python3 -c 'import json,os; print(" ".join(sorted(json.loads(os.environ["SNAP"])["data"].get("data") or {})))'; }
version(){ SNAP="$1" python3 -c 'import json,os; d=json.loads(os.environ["SNAP"])["data"]; print("deleted" if d.get("data") is None else d["metadata"]["version"])'; }

TOKEN="$(field "$SRC" token_search)"
[ -n "$TOKEN" ] || die "$SRC_KV has no token_search. Run scripts/seed-hippocampus-vault.sh add-search first."
VERSION="$(version "$DST")"
[ "$VERSION" != deleted ] || die "the current version of $DST_KV is soft-deleted."

HELD="$(field "$DST" hippocampus_token)"
if [ -n "$HELD" ] && [ "$ROTATE" = 0 ]; then
  if [ "$HELD" = "$TOKEN" ]; then
    echo "kept: $DST_KV hippocampus_token already matches the source"
  else
    echo "kept: $DST_KV hippocampus_token differs from the source; run with --rotate to copy it again"
  fi
  exit 0
fi

BEFORE="$(names "$DST")"
printf '%s' "$TOKEN" | vault kv patch -cas="$VERSION" "$DST_KV" hippocampus_token=- >/dev/null \
  || die "the write failed. Another writer may have changed $DST_KV; run this again."

AFTER="$(vault kv get -format=json "$DST_KV")" || die "wrote, but cannot read $DST_KV back."
[ "$(field "$AFTER" hippocampus_token)" = "$TOKEN" ] || die "the value read back differs from the write."
for n in $BEFORE; do
  case " $(names "$AFTER") " in *" $n "*) ;; *) die "field $n is gone from $DST_KV after the write." ;; esac
done
echo "wrote $DST_KV hippocampus_token: ${#TOKEN} characters, matches the write; $(echo "$BEFORE" | wc -w | tr -d ' ') other field(s) kept"
echo "Next: run petedio-search's deploy workflow on main."
