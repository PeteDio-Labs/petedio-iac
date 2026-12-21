#!/usr/bin/env bash
# seed-pete-bot-windows-token.sh — put the patch window dispatcher's GitHub token into Vault at
# kv/services/pete-bot, as windows_token (PET-1032). Modeled on seed-pete-bot-plane-key.sh.
#
# WHAT READS IT. Reflex's window dispatcher on 237. At each patch slot it starts lab-window.yml in
# petedio-iac with the slot's name, because GitHub starts that workflow's schedule hours late. The
# run signs in as its own Vault role from main and re-checks the slot against the clock, so a
# stolen token can start a run and patch nothing outside a slot.
#
# WHAT THE TOKEN MAY DO. A fine-grained personal access token, resource owner PeteDio-Labs, ONE
# repository (petedio-iac), and only Actions read and write plus the default metadata read. This
# script asks GitHub what the token reaches before it writes, and refuses a token whose repository list is not
# exactly petedio-iac (GitHub lists a fine-grained token's repositories at /user/repos). It cannot prove Actions write, because the repository is public; the first
# dispatch in the Reflex log does.
#
# WHAT THIS DOES NOT DO. It does not create the token. That is a browser step in GitHub's
# settings. A pete-bot deploy (a push to main, or scripts/deploy-pete-bot.sh) delivers the value
# to 237. The token is never printed and never passed in argv.
#
#   Vault token: $VAULT_TOKEN, else the macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM.
#   This script never prompts for it.
#
# Usage:
#   ./scripts/seed-pete-bot-windows-token.sh <file holding the token>
#   ./scripts/seed-pete-bot-windows-token.sh --shred <file>   # delete the file afterward
set -euo pipefail
umask 077

SHRED=0
FILE=""
for arg in "$@"; do
  case "$arg" in
    --shred) SHRED=1 ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
    -*) printf 'unknown argument: %s\n' "$arg" >&2; exit 2 ;;
    *) FILE="$arg" ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
DEST_PATH="kv/services/pete-bot"
REPO="PeteDio-Labs/petedio-iac"
WORKFLOW="lab-window.yml"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }

for t in vault curl jq; do command -v "$t" >/dev/null || die "$t not in PATH."; done  # lint-ok: a tool-presence check, nothing is downloaded
[ -n "$FILE" ] && [ -f "$FILE" ] || die "give the file that holds the token: $0 <file>"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
tr -d '[:space:]' < "$FILE" > "$TMP/tok"
LEN="$(wc -c < "$TMP/tok" | tr -d ' ')"
[ "$LEN" -ge 40 ] && grep -q '^[A-Za-z0-9_]*$' "$TMP/tok" || die "the file does not hold a GitHub token ($LEN characters)."
case "$(cut -c1-11 "$TMP/tok")" in github_pat_) ;; *) die "this is not a fine-grained token (it must start github_pat_).";; esac

gh_get() {  # <path>; prints the HTTP status
  printf 'Authorization: Bearer %s\n' "$(cat "$TMP/tok")" | curl -sS --max-time 20 -o /dev/null -w '%{http_code}' \
    -H @- -H 'Accept: application/vnd.github+json' -H 'X-GitHub-Api-Version: 2022-11-28' "https://api.github.com$1"
}

step "Asking GitHub what the token reaches"
CODE="$(gh_get "/repos/$REPO/actions/workflows/$WORKFLOW")" || die "cannot reach api.github.com."
[ "$CODE" = 200 ] || die "the token cannot read $WORKFLOW in $REPO (HTTP $CODE)."
# petedio-iac is public, so this read proves nothing about Actions write. The first real dispatch does.
echo "  reads the $WORKFLOW workflow in $REPO (public, so this does not prove Actions write)"
# A fine-grained token lists exactly the repositories it was given. Require that list to be petedio-iac alone.
printf 'Authorization: Bearer %s\n' "$(cat "$TMP/tok")" | curl -sS --max-time 20 -o "$TMP/repos.json" \
  -H @- -H 'Accept: application/vnd.github+json' -H 'X-GitHub-Api-Version: 2022-11-28' \
  "https://api.github.com/user/repos?per_page=100" || die "cannot list the repositories the token reaches."  # lint-ok: a JSON answer read by jq, not a download
NAMES="$(jq -r 'if type=="array" then map(.full_name) | sort | join(" ") else "unreadable" end' "$TMP/repos.json" 2>/dev/null || echo unreadable)"
[ "$NAMES" = "$REPO" ] || die "the token reaches '$NAMES', not only $REPO. Limit it to the one repository."
echo "  reaches only $REPO"

step "Vault"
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

step "Writing windows_token to $DEST_PATH"
BEFORE="$(vault kv get -format=json "$DEST_PATH" 2>/dev/null | jq -r '.data.data | keys | join(" ")')" \
  || die "cannot read $DEST_PATH. Run scripts/seed-pete-bot-vault.sh first."
[ -n "$BEFORE" ] || die "$DEST_PATH is empty."
vault kv patch "$DEST_PATH" windows_token=- < "$TMP/tok" >/dev/null || die "vault kv patch failed for $DEST_PATH."

step "Verifying by read-back"
vault kv get -field=windows_token "$DEST_PATH" 2>/dev/null | tr -d '[:space:]' > "$TMP/back" || die "cannot read $DEST_PATH back."
cmp -s "$TMP/tok" "$TMP/back" || die "the value read back differs from the one written."
AFTER="$(vault kv get -format=json "$DEST_PATH" | jq -r '.data.data | keys | join(" ")')"
for f in $BEFORE; do
  case " $AFTER " in *" $f "*) ;; *) die "the patch dropped the field $f." ;; esac
done
echo "  windows_token matches ($LEN characters); fields before: $BEFORE"
echo "                                          fields after:  $AFTER"
if [ "$SHRED" = 1 ]; then rm -f "$FILE"; echo "  deleted $FILE"; fi

step "Next"
echo "  Deploy pete-bot (a merge to its main, or scripts/deploy-pete-bot.sh). The log then reads: [Windows] The patch window dispatcher is on."
