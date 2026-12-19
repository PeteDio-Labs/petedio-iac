#!/usr/bin/env bash
# seed-pete-bot-lab-action-token.sh — place the token Reflex uses to start a guest restart, as
# github_lab_action_token in kv/services/pete-bot (PET-1069).
#
# WHAT READS IT. The DOWN alert's restart card. When you tap Confirm, Reflex dispatches
# lab-action.yml's guest_restart in petedio-iac. The run then waits on your tap on the
# lab-write environment, so this token starts a request and approves nothing.
#
# WHICH TOKEN. A fine-grained personal access token that you mint on GitHub, with
#   Resource owner PeteDio-Labs, Repository access: only petedio-iac,
#   Repository permissions: Actions read and write, Metadata read. Nothing else.
# Set a short expiry and rotate it by running this script again.
#
# HOW IT GETS HERE. Paste the token at the hidden prompt, or pipe it on stdin. It never
# reaches argv or the terminal log.
#
# WHAT THIS CHECKS BEFORE IT WRITES
#   1. The token can read lab-action.yml in petedio-iac.
#   2. The token cannot read petedio-vault, so it is not wider than one repository.
#
# WHY A PATCH. kv/services/pete-bot also holds the Discord token and the bearers.
# `vault kv patch` writes this one field and keeps the others, and the read-back proves it.
#
#   Vault token: $VAULT_TOKEN, else the macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM.
#
# THE ORDER: this script, then a pete-bot deploy (a push to main, or a dispatch of deploy.yml).
#
# Usage:
#   ./scripts/seed-pete-bot-lab-action-token.sh
#   printf '%s' "$TOKEN" | ./scripts/seed-pete-bot-lab-action-token.sh
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
DEST_PATH="kv/services/pete-bot"
FIELD="github_lab_action_token"
GH_API="${GH_API:-https://api.github.com}"
TARGET_REPO="PeteDio-Labs/petedio-iac"
WORKFLOW="lab-action.yml"
WIDER_REPO="PeteDio-Labs/petedio-vault"

die()  { printf '\033[31mERROR\033[0m %s\n' "$*" >&2; exit 1; }
step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

for arg in "$@"; do
  case "$arg" in
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    *) die "unknown argument: $arg" ;;
  esac
done
for t in vault curl jq; do command -v "$t" >/dev/null || die "$t not in PATH"; done

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# The token reaches curl on stdin as a header, never in argv.
gh_status() {  # <path>; prints the HTTP status
  printf 'Authorization: Bearer %s\n' "$(cat "$TMP/key")" | curl -sS --max-time 20 -o "$TMP/out.json" -w '%{http_code}' \
    -H @- -H 'Accept: application/vnd.github+json' "$GH_API$1"
}

step "Vault"
if [ -z "${VAULT_TOKEN:-}" ] && command -v security >/dev/null; then
  VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
fi
[ -n "${VAULT_TOKEN:-}" ] \
  || die "no VAULT_TOKEN and no Keychain item '$VAULT_TOKEN_KEYCHAIN_ITEM'. Export VAULT_TOKEN, then run this again."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "the Vault token is invalid, or Vault is sealed. Run scripts/pet-secrets doctor."
echo "  reachable, and the token is valid"

step "The GitHub token"
if [ -t 0 ]; then
  printf '  Paste the fine-grained token (input hidden): ' >&2
  IFS= read -rs RAW; printf '\n' >&2
else
  IFS= read -r RAW || true
fi
printf '%s' "$RAW" | tr -d '[:space:]' > "$TMP/key"
unset RAW
LEN="$(wc -c < "$TMP/key" | tr -d ' ')"
[ "$LEN" -ge 40 ] || die "the token is $LEN characters, which is not a GitHub token."
grep -q '^[A-Za-z0-9_]*$' "$TMP/key" || die "the token holds characters outside [A-Za-z0-9_]."
case "$(cut -c1-11 "$TMP/key")" in
  github_pat_) ;;
  *) die "the token is not a fine-grained one (github_pat_...). A classic token reaches too much." ;;
esac
echo "  $LEN characters, fine-grained"

step "Checking its reach"
CODE="$(gh_status "/repos/$TARGET_REPO/actions/workflows/$WORKFLOW")" || die "cannot reach $GH_API."
[ "$CODE" = 200 ] || die "GitHub answered the $WORKFLOW read with HTTP $CODE. The token is wrong, expired, or lacks Actions on $TARGET_REPO."
echo "  reads $TARGET_REPO $WORKFLOW"
CODE="$(gh_status "/repos/$WIDER_REPO")" || die "cannot reach $GH_API."
[ "$CODE" = 404 ] || [ "$CODE" = 403 ] \
  || die "GitHub answered a read of $WIDER_REPO with HTTP $CODE, so the token reaches more than one repository. Mint it again with only $TARGET_REPO."
echo "  cannot read $WIDER_REPO"

step "Writing $FIELD to $DEST_PATH"
BEFORE="$(vault kv get -format=json "$DEST_PATH" 2>/dev/null | jq -r '.data.data | keys | join(" ")')" \
  || die "cannot read $DEST_PATH. Run scripts/seed-pete-bot-vault.sh first."
[ -n "$BEFORE" ] || die "$DEST_PATH is empty."
# key=- reads the value from stdin, so it never reaches argv.
vault kv patch "$DEST_PATH" "$FIELD=-" < "$TMP/key" >/dev/null || die "vault kv patch failed for $DEST_PATH."

step "Verifying by read-back"
vault kv get -field="$FIELD" "$DEST_PATH" 2>/dev/null | tr -d '[:space:]' > "$TMP/back" || die "cannot read $DEST_PATH back."
cmp -s "$TMP/key" "$TMP/back" || die "the value read back differs from the one written."
AFTER="$(vault kv get -format=json "$DEST_PATH" | jq -r '.data.data | keys | join(" ")')"
for f in $BEFORE; do
  case " $AFTER " in *" $f "*) ;; *) die "the patch dropped the field $f." ;; esac
done
echo "  $FIELD matches; fields before: $BEFORE"
echo "                  fields after:  $AFTER"

step "Next"
cat <<'TXT'
  Deploy pete-bot (a push to main, or dispatch deploy.yml). The next DOWN alert for a listed guest
  then carries a Confirm button. To rotate, mint a new token and run this again.
TXT
