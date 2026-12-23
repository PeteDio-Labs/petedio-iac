#!/usr/bin/env bash
# seed-pete-bot-lab-restart-app.sh — put the restart card's GitHub App identity into Vault at
# kv/services/pete-bot, as lab_restart_app_id, lab_restart_installation_id and lab_restart_app_pem
# (PET-1069). Modeled on seed-pete-bot-desk-app.sh.
#
# WHAT READS IT. Reflex's restart card on a DOWN alert. When you tap Confirm, Reflex mints a
# one-hour installation token from this App, cut to petedio-iac, and starts lab-action.yml's
# guest_restart. The run then waits on your tap on the lab-write environment, so a stolen key
# starts a request and approves nothing.
#
# WHAT THE APP MAY DO. actions:write and metadata:read on petedio-iac, and nothing else. It
# cannot read or write contents, cannot merge, and is none of the Apps that author, review or
# merge PRs.
#
# WHERE IT IS INSTALLED. One repository, petedio-iac. An install that reaches any other
# repository is a refusal.
#
# WHY THIS CHECKS ITS OWN SCOPE. The script mints a token with the App's own key and asks
# GitHub what the install holds, before it writes. A widened permission is caught here.
#
# WHAT THIS DOES NOT DO. It does not create the App, generate its key or install it. Those
# are browser steps. A pete-bot deploy (a push to main, or a dispatch of deploy.yml) delivers
# the identity to media-dash-237.
#
#   Vault token: $VAULT_TOKEN, else the macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM.
#   This script never prompts for it.
#
# The key is never printed and never passed in argv. Verification reads properties back,
# never values.
#
# Usage:
#   ./scripts/seed-pete-bot-lab-restart-app.sh ~/Downloads/pete-bot-lab-restart.*.private-key.pem
#   ./scripts/seed-pete-bot-lab-restart-app.sh --shred <pem>   # delete the file afterward
#   APP_ID=... INSTALLATION_ID=... ./scripts/seed-pete-bot-lab-restart-app.sh <pem>
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
HOMELAB="$REPO_ROOT/environments/homelab"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$HOMELAB/vault-ca.crt}"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
VAULT_PATH="kv/services/pete-bot"
ORG="PeteDio-Labs"
APP_SLUG="${APP_SLUG:-pete-bot-lab-restart}"
# The whole permission set, as GitHub reports it: sorted key=value pairs, comma-joined.
WANT_PERMS="actions=write,metadata=read"
# The repositories the install may reach. The install may reach fewer, never more.
ALLOWED_REPOS=(petedio-iac)
# Apps that author, review or merge PRs. This App must be none of them.
OTHER_APPS=(
  "kv/services/codex-review-app|the Codex reviewer"
  "kv/services/claude-workspace-mirror|the workspace mirror"
  "kv/services/claude-vault-push|the vault push"
  "kv/services/claude-code-push|the code push"
  "kv/services/claude-ops-github|claude-ops"
)
# The merge desk's App id sits in the bot's own path under another field name.
DESK_PATH="kv/services/pete-bot"

die()  { printf '\033[31mERROR\033[0m %s\n' "$*" >&2; exit 1; }
step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

SHRED=0
PEM_FILE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --shred) SHRED=1 ;;
    -h|--help) sed -n '2,38p' "$0"; exit 0 ;;
    *) PEM_FILE="$1" ;;
  esac
  shift
done

# ---------------------------------------------------------------- the key file
[ -n "$PEM_FILE" ] || die "Pass the .pem downloaded from the App settings page. See --help."
[ -f "$PEM_FILE" ] || die "No such file: $PEM_FILE"
for t in vault openssl curl jq gh security; do command -v "$t" >/dev/null || die "$t not in PATH"; done  # lint-ok: a presence check for curl; the script downloads nothing, it reads GitHub JSON

step "Checking the private key"
LINES="$(wc -l < "$PEM_FILE" | tr -d ' ')"
[ "$LINES" -ge 3 ] || die "This PEM is $LINES line(s); its newlines are gone. Download it again; do not retype it."
grep -q -- "-----BEGIN" "$PEM_FILE" || die "No PEM header found in $PEM_FILE."
openssl rsa -in "$PEM_FILE" -noout -check >/dev/null 2>&1 \
  || openssl pkey -in "$PEM_FILE" -noout -check >/dev/null 2>&1 \
  || die "openssl cannot parse $PEM_FILE as a private key."
echo "  $LINES lines, header present, openssl parses it."

# ------------------------------------------------------------------- the ids
step "Resolving app_id and installation_id"
APP_ID="${APP_ID:-}"
INSTALLATION_ID="${INSTALLATION_ID:-}"
if [ -z "$APP_ID" ] || [ -z "$INSTALLATION_ID" ]; then
  # Discovery only. The App's own key re-reads the install below.
  INST_JSON="$(gh api "/orgs/$ORG/installations" --paginate \
      --jq ".installations[] | select(.app_slug==\"$APP_SLUG\")")" \
    || die "gh could not list $ORG's installations. Set APP_ID and INSTALLATION_ID, and run this again."
  [ -n "$INST_JSON" ] || die "No installation of '$APP_SLUG' on $ORG.
  Install the App first: github.com/organizations/$ORG/settings/apps/$APP_SLUG/installations"
  APP_ID="${APP_ID:-$(printf '%s' "$INST_JSON" | jq -r '.app_id')}"
  INSTALLATION_ID="${INSTALLATION_ID:-$(printf '%s' "$INST_JSON" | jq -r '.id')}"
fi
case "$APP_ID" in ''|*[!0-9]*) die "app_id is not numeric: '$APP_ID'" ;; esac
case "$INSTALLATION_ID" in ''|*[!0-9]*) die "installation_id is not numeric: '$INSTALLATION_ID'" ;; esac
echo "  app_id=$APP_ID  installation_id=$INSTALLATION_ID"

# ---------------------------------------------------------------------- vault
step "Authenticating to Vault"
[ -f "$VAULT_CACERT" ] || die "VAULT_CACERT not found at '$VAULT_CACERT'. Run the script from the repo, or export VAULT_CACERT."
if [ -z "${VAULT_TOKEN:-}" ]; then
  if [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
    VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
  else
    echo "PET-1060: scripts no longer read the saved root token from the Keychain by default. Set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh, or set VAULT_ALLOW_KEYCHAIN_ROOT=1 for this run." >&2
  fi
fi
[ -n "${VAULT_TOKEN:-}" ] || die "No Vault token. Export VAULT_TOKEN, or store it in the Keychain item '$VAULT_TOKEN_KEYCHAIN_ITEM'."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "Vault rejected the token, or $VAULT_ADDR is unreachable.
  Run ./scripts/pet-secrets doctor to see whether Vault is sealed."

step "Checking this App id against the other Apps"
# A failed read dies with that fact. A sealed Vault must never read as "no conflict found".
# Vault's "No value found" and "No data found" (a soft-deleted path) are the failures that mean absent: kv/services/claude-ops-github
# was unseeded on 2026-10-01, and an App with no key in Vault cannot be this one.
for entry in "${OTHER_APPS[@]}"; do
  path="${entry%%|*}" owner="${entry#*|}"
  if ! other_id="$(vault kv get -field=app_id "$path" 2>&1)"; then
    case "$other_id" in
      "No value found at "*|"No data found at "*) echo "  $path is not seeded ($owner), so it cannot conflict."; continue ;;
    esac
    die "Could not read $path to compare its app_id. Vault said:
  $other_id
  Run ./scripts/pet-secrets doctor, unseal if needed, and run this again."
  fi
  [ "$other_id" != "$APP_ID" ] || die "App $APP_ID is $owner's App, seeded at $path.
  The restart card needs its own App, $APP_SLUG."
done
# The same rule as the loop: only "absent" passes. A permission error here once read as "no desk App", which skipped the check.
if ! desk_id="$(vault kv get -field=desk_app_id "$DESK_PATH" 2>&1)"; then
  case "$desk_id" in
    "No value found at "*|"No data found at "*|'Field "desk_app_id" not present'*) desk_id="" ;;
    *) die "Could not read $DESK_PATH to compare the merge desk's app_id. Vault said:
  $desk_id
  Run ./scripts/pet-secrets doctor, unseal if needed, and run this again." ;;
  esac
fi
[ -z "$desk_id" ] || [ "$desk_id" != "$APP_ID" ] || die "App $APP_ID is the merge desk's App. The restart card needs its own App, $APP_SLUG."
echo "  app $APP_ID matches none of them, the merge desk included."

# ---------------------------------------------------------------- scope proof
step "Asking GitHub what this App's own key proves"
b64url() { openssl base64 -A | tr '+/' '-_' | tr -d '='; }
NOW="$(date +%s)"
JWT_H="$(printf '{"alg":"RS256","typ":"JWT"}' | b64url)"
JWT_P="$(printf '{"iat":%d,"exp":%d,"iss":"%s"}' "$((NOW - 60))" "$((NOW + 480))" "$APP_ID" | b64url)"
JWT_S="$(printf '%s.%s' "$JWT_H" "$JWT_P" | openssl dgst -sha256 -sign "$PEM_FILE" -binary | b64url)"
JWT="${JWT_H}.${JWT_P}.${JWT_S}"
gh_jwt() {
  printf 'Authorization: Bearer %s\n' "$JWT" | curl -sS --max-time 20 -H @- \
    -H "Accept: application/vnd.github+json" -H "X-GitHub-Api-Version: 2022-11-28" "$@"
}
APP_JSON="$(gh_jwt "https://api.github.com/app")"
INSTALL_JSON="$(gh_jwt "https://api.github.com/app/installations/${INSTALLATION_ID}")"
TOK_JSON="$(gh_jwt -X POST "https://api.github.com/app/installations/${INSTALLATION_ID}/access_tokens")"
unset JWT JWT_S

GOT_SLUG="$(printf '%s' "$APP_JSON" | jq -r '.slug // empty')"
[ "$GOT_SLUG" = "$APP_SLUG" ] || die "This key belongs to App '${GOT_SLUG:-unknown}', not $APP_SLUG. GitHub said:
  $(printf '%s' "$APP_JSON" | jq -r '.message // empty' | head -c 300)"

SEL="$(printf '%s' "$INSTALL_JSON" | jq -r '.repository_selection // empty')"
ACCOUNT="$(printf '%s' "$INSTALL_JSON" | jq -r '.account.login // empty')"
[ -n "$SEL" ] || die "GitHub would not describe installation $INSTALLATION_ID. It said:
  $(printf '%s' "$INSTALL_JSON" | jq -r '.message // .' | head -c 300)"
[ "$ACCOUNT" = "$ORG" ] || die "Installation $INSTALLATION_ID is on '$ACCOUNT', not $ORG."
[ "$SEL" = "selected" ] || die "The installation has repository_selection=$SEL. It must reach selected repositories only.
  Change it at github.com/organizations/$ORG/settings/installations/$INSTALLATION_ID"

GOT_PERMS="$(printf '%s' "$INSTALL_JSON" | jq -r '.permissions | to_entries | sort_by(.key) | map("\(.key)=\(.value)") | join(",")')"
[ "$GOT_PERMS" = "$WANT_PERMS" ] || die "The App holds permissions: $GOT_PERMS
  It must hold exactly: $WANT_PERMS
  Any other permission is a refusal. Fix it at
  github.com/organizations/$ORG/settings/apps/$APP_SLUG/permissions, accept the change on the
  install, and run this again."
echo "  slug=$GOT_SLUG, account=$ACCOUNT, repository_selection=selected, permissions=$GOT_PERMS"

TOKEN="$(printf '%s' "$TOK_JSON" | jq -r '.token // empty')"
[ -n "$TOKEN" ] || die "GitHub would not mint an installation token. It said:
  $(printf '%s' "$TOK_JSON" | jq -r '.message // .' | head -c 300)"
REACHED="$(printf 'Authorization: token %s\n' "$TOKEN" | curl -sS --max-time 20 -H @- \
  -H "Accept: application/vnd.github+json" -H "X-GitHub-Api-Version: 2022-11-28" \
  "https://api.github.com/installation/repositories?per_page=100" | jq -r '.repositories[]?.name')"
unset TOKEN
[ -n "$REACHED" ] || die "A token minted from this key reaches no repository. Install the App on petedio-iac."
COUNT=0
for r in $REACHED; do
  COUNT=$((COUNT + 1))
  case " ${ALLOWED_REPOS[*]} " in
    *" $r "*) ;;
    *) die "A token minted from this key reaches $r, which is not on ALLOWED_REPOS. Remove it from the install." ;;
  esac
done
echo "  A token minted from this key reaches $COUNT repositories, all on ALLOWED_REPOS: $(printf '%s' "$REACHED" | tr '\n' ' ')"

# ----------------------------------------------------------------- vault write
step "Writing three fields of $VAULT_PATH"
names() { vault kv get -format=json "$VAULT_PATH" | jq -r '.data.data | keys | sort | join(" ")'; }
BEFORE="$(names)" || die "$VAULT_PATH is absent or unreadable. Run scripts/seed-pete-bot-vault.sh first."
DISCORD_SUM="$(vault kv get -field=discord_token "$VAULT_PATH" | openssl dgst -sha256)"
jq -n --rawfile pem "$PEM_FILE" --arg app_id "$APP_ID" --arg installation_id "$INSTALLATION_ID" \
  '{lab_restart_app_id: $app_id, lab_restart_installation_id: $installation_id, lab_restart_app_pem: $pem}' \
  | vault kv patch "$VAULT_PATH" - >/dev/null || die "vault kv patch failed for $VAULT_PATH."

step "Verifying by read-back (never printing the key)"
[ "$(vault kv get -field=lab_restart_app_id "$VAULT_PATH")" = "$APP_ID" ] || die "lab_restart_app_id read-back mismatch."
[ "$(vault kv get -field=lab_restart_installation_id "$VAULT_PATH")" = "$INSTALLATION_ID" ] || die "lab_restart_installation_id read-back mismatch."
BACK_LINES="$(vault kv get -field=lab_restart_app_pem "$VAULT_PATH" | wc -l | tr -d ' ')"
[ "$BACK_LINES" -ge 3 ] || die "lab_restart_app_pem came back as $BACK_LINES line(s); the newlines did not survive."
vault kv get -field=lab_restart_app_pem "$VAULT_PATH" \
  | { openssl rsa -noout -check >/dev/null 2>&1 || openssl pkey -noout -check >/dev/null 2>&1; } \
  || die "lab_restart_app_pem read back from Vault does not parse as a key."
[ "$(vault kv get -field=discord_token "$VAULT_PATH" | openssl dgst -sha256)" = "$DISCORD_SUM" ] \
  || die "the patch changed discord_token."
AFTER="$(names)"
for f in $BEFORE; do
  case " $AFTER " in *" $f "*) ;; *) die "the patch dropped the field $f." ;; esac
done
echo "  lab_restart_app_id, lab_restart_installation_id, and a $BACK_LINES-line key that openssl accepts."
echo "  fields: $AFTER"

# -------------------------------------------------------------------- cleanup
if [ "$SHRED" -eq 1 ]; then
  step "Removing the downloaded key"
  rm -P "$PEM_FILE" 2>/dev/null || rm -f "$PEM_FILE"
  echo "  $PEM_FILE removed."
else
  step "The downloaded key is still on disk"
  echo "  $PEM_FILE"
  echo "  It can start workflows in petedio-iac. Delete it, or run this again with --shred."
fi

step "Next"
cat <<TXT
  To deliver the identity to media-dash-237, merge to pete-bot's main or dispatch its deploy.yml.
  The next DOWN alert for a listed guest then carries a Confirm button.
  To rotate the key, generate a new one on the App's page, run this script with it, deploy,
  then delete the old key on the App's page.
TXT
