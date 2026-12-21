#!/usr/bin/env bash
# seed-authentik-api-token.sh — mint an Authentik API token and write it to Vault (PET-946).
#
# WHY. scripts/seed-vault-oidc.sh calls Authentik's API. The bootstrap_token at
# kv/services/authentik answers `403 Token invalid/expired`, so the seed has no working
# credential. This script mints one that works and stores it where the seed reads it:
#   kv/admin/authentik-api, key api_token
# It does not use kv/services/*: the ansible policy reads every path there (and kv/iac/*), the
# claude-ops policy reads kv/services/authentik, and an Authentik admin token must reach none of
# them. kv/admin/* is the prefix no broad policy reads (PET-702): only the root token does, and
# this script and seed-vault-oidc.sh both run with it.
#
# HOW. Authentik's own shell mints the token, so no existing token is needed. It runs
# `docker compose exec server ak shell -c <code>` on the copy that serves auth.pdlab.dev and
# reads one marker line from stdout. Since PET-932 that copy is the AWS host (the default): the
# script finds it by its project tag and runs the command through SSM Run Command. --lab mints on
# LXC 119 instead, through pve03 and `pct exec`, for a rollback that makes the lab serve again.
# SSM keeps a command's output for 30 days, so the AWS path mints a token that lives 4 hours, not
# 24: the key sits in that output, and the seed needs it for minutes. The lab path keeps 24 hours.
# The code carries no secret. The token key travels back on stdout only: it is never an argument on any hop and never printed. It then goes to Vault on
# stdin, and the script reads it back from Vault and proves it against the Authentik API.
#
# The token belongs to $AUTHENTIK_USER (default akadmin), has intent `api`, and expires after 24
# hours on the lab (Pedro, 2026-11-18) and 4 hours on AWS: the seed needs it once.
# Sign-in through Authentik does not use it, so
# nothing breaks when it dies. To run the seed again later, run this script again. Each run deletes
# the token with the same identifier and mints a new one.
#
#   Vault token: $VAULT_TOKEN, else macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM. No prompt.
#   AWS:         --profile <name>, an account 847547470418 profile that can use SSM on the host
#   SSH (--lab): $PVE_SSH_KEY (default ~/.ssh/id_ed25519_proxmox_pedro), root@pve03
#   Authentik:   $AUTHENTIK_URL (default https://auth.pdlab.dev), $AUTHENTIK_USER (default akadmin)
#
# Bash 3.2 compatible (the Mac's /bin/bash): the Python lives in a function, never in a heredoc
# inside $( ). Checked by .github/workflows/bash32.yml.
#
# Usage:
#   ./scripts/seed-authentik-api-token.sh --profile <aws profile>   # the AWS copy, which serves
#   ./scripts/seed-authentik-api-token.sh --lab                     # LXC 119, after a return to the lab
set -euo pipefail
umask 077

MODE=aws; PROFILE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --profile) PROFILE="${2:?--profile needs a name}"; shift 2 ;;
    --lab) MODE=lab; shift ;;
    -h|--help) sed -n '2,38p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done
[ "$MODE" = lab ] || [ -n "$PROFILE" ] || { echo "ABORT: pass --profile <aws profile> (the AWS copy serves auth.pdlab.dev), or --lab for LXC 119." >&2; exit 2; }
[ "$MODE" = aws ] || [ -z "$PROFILE" ] || { echo "ABORT: --lab and --profile do not go together." >&2; exit 2; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
HOMELAB="$REPO_ROOT/environments/homelab"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$HOMELAB/vault-ca.crt}"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
AUTHENTIK_URL="${AUTHENTIK_URL:-https://auth.pdlab.dev}"
AUTHENTIK_USER="${AUTHENTIK_USER:-akadmin}"
VAULT_PATH="kv/admin/authentik-api"
TOKEN_ID="vault-oidc-seed"

PVE03="root@192.168.50.10"
PVE_SSH_KEY="${PVE_SSH_KEY:-$HOME/.ssh/id_ed25519_proxmox_pedro}"
pve03() { ssh -o ConnectTimeout=8 -o IdentitiesOnly=yes -i "$PVE_SSH_KEY" "$PVE03" "$@"; }
CT=119
COMPOSE=/opt/authentik/docker-compose.yml
ACCT="847547470418"; REGION="us-east-2"

die()  { printf '\033[31mERROR\033[0m %s\n' "$*" >&2; exit 1; }
step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

for t in vault curl base64; do command -v "$t" >/dev/null || die "$t not in PATH"; done
if [ "$MODE" = lab ]; then
  command -v ssh >/dev/null || die "ssh not in PATH"
  [ -f "$PVE_SSH_KEY" ] || die "No SSH key at $PVE_SSH_KEY. Set PVE_SSH_KEY to the key root@pve03 accepts."
  MINT_HOURS=24
else
  for t in aws jq; do command -v "$t" >/dev/null || die "$t not in PATH"; done
  MINT_HOURS=4
fi
case "$AUTHENTIK_USER" in
  *[!A-Za-z0-9_.-]*|"") die "AUTHENTIK_USER must be letters, digits, dot, dash or underscore." ;;
esac

# The code ak shell runs. It holds no secret. Failure raises, which makes ak shell exit non-zero.
mint_code() {
cat <<'PY'
import os
from datetime import timedelta
from django.utils.timezone import now
from authentik.core.models import Token, TokenIntents, User
user = User.objects.get(username=os.environ["AK_MINT_USER"])
Token.objects.filter(identifier=os.environ["AK_MINT_ID"]).delete()
token = Token.objects.create(
    identifier=os.environ["AK_MINT_ID"],
    intent=TokenIntents.INTENT_API,
    user=user,
    expiring=True,
    expires=now() + timedelta(hours=int(os.environ["AK_MINT_HOURS"])),
    description="Vault OIDC seed (PET-946). Short-lived. Minted by scripts/seed-authentik-api-token.sh.",
)
print("MINTED_TOKEN_KEY=" + token.key)
PY
}

step "Authenticating to Vault"
[ -f "$VAULT_CACERT" ] || die "VAULT_CACERT not found at '$VAULT_CACERT'. Run this from inside the repo, or export VAULT_CACERT."
if [ -z "${VAULT_TOKEN:-}" ]; then
  if [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
    VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
  else
    echo "PET-1060: scripts no longer read the saved root token from the Keychain by default. Set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh, or set VAULT_ALLOW_KEYCHAIN_ROOT=1 for this run." >&2
  fi
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no Vault token: set VAULT_TOKEN or add the Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM. This script does not prompt."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "Vault rejected the token, or $VAULT_ADDR is unreachable."

# The code goes over as base64: only A-Z a-z 0-9 + / = reach the remote shell, so one level of
# single quotes is safe. The values in the two -e flags and AK_MINT_HOURS are not secrets.
CODE_B64="$(mint_code | base64 | tr -d '\n')"
[ -n "$CODE_B64" ] || die "could not encode the mint code."
EXEC_PY="exec(__import__(\"base64\").b64decode(\"$CODE_B64\").decode())"
MINT_ENV="-e AK_MINT_USER='$AUTHENTIK_USER' -e AK_MINT_ID='$TOKEN_ID' -e AK_MINT_HOURS='$MINT_HOURS'"

if [ "$MODE" = lab ]; then
  step "Checking Authentik runs in LXC $CT before minting"
  SERVER_ID="$(pve03 "pct exec $CT -- docker compose -f $COMPOSE ps -q server" </dev/null)" \
    || die "could not list containers in LXC $CT through pve03. Nothing was minted."
  [ -n "$SERVER_ID" ] || die "no running 'server' container in LXC $CT. Nothing was minted. If the AWS copy serves, run this with --profile."

  step "Minting the token in Authentik on LXC $CT (the key is not printed)"
  # pct exec passes the arguments on without a second shell.
  MINT_OUT="$(pve03 "pct exec $CT -- docker compose -f $COMPOSE exec -T $MINT_ENV server ak shell -c '$EXEC_PY'" </dev/null)" \
    || die "ak shell failed. Nothing was written to Vault. The user '$AUTHENTIK_USER' must exist in Authentik."
else
  TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
  aws_(){ aws --profile "$PROFILE" --region "$REGION" --no-cli-pager "$@"; }
  step "Finding the AWS Authentik host"
  GOT="$(aws_ sts get-caller-identity --query Account --output text 2>/dev/null || true)"
  [ "$GOT" = "$ACCT" ] || die "profile '$PROFILE' is account '${GOT:-unreadable}', not $ACCT. Nothing was minted."
  aws_ ec2 describe-instances --filters Name=tag:project,Values=petedio-authentik Name=instance-state-name,Values=running --query 'Reservations[].Instances[].InstanceId' --output json > "$TMP/inst.json" || die "could not list the instances. Nothing was minted."
  [ "$(jq 'length' "$TMP/inst.json")" = 1 ] || die "found $(jq 'length' "$TMP/inst.json") running instances tagged project=petedio-authentik, not 1. Nothing was minted."
  IID="$(jq -r '.[0]' "$TMP/inst.json")"
  echo "  account $ACCT, host $IID"

  step "Minting the token in Authentik on the AWS host (the key is not printed; it lives $MINT_HOURS hours)"
  jq -n --arg c "cd /opt/authentik && docker compose exec -T $MINT_ENV server ak shell -c '$EXEC_PY'" '{commands: ["set -eu", $c]}' > "$TMP/ssm-params.json"
  CID="$(aws_ ssm send-command --instance-ids "$IID" --document-name AWS-RunShellScript --comment "seed-authentik-api-token (PET-947)" --parameters "file://$TMP/ssm-params.json" --query Command.CommandId --output text)" \
    || die "could not send the SSM command. Nothing was minted."
  ST=Pending; i=0
  while [ "$i" -lt 60 ]; do
    sleep 5; i=$((i + 1))
    aws_ ssm get-command-invocation --command-id "$CID" --instance-id "$IID" --output json > "$TMP/ssm.json" 2>/dev/null || continue
    ST="$(jq -r .Status "$TMP/ssm.json")"
    case "$ST" in Pending|InProgress|Delayed) : ;; *) break ;; esac
  done
  [ "$ST" = Success ] || die "the mint on the AWS host ended as $ST: $(jq -r '.StandardErrorContent // ""' "$TMP/ssm.json" 2>/dev/null | tail -n 3 | cut -c1-300). Nothing was written to Vault."
  MINT_OUT="$(jq -r '.StandardOutputContent // ""' "$TMP/ssm.json")"
fi
TOKEN_KEY="$(printf '%s\n' "$MINT_OUT" | sed -n 's/^MINTED_TOKEN_KEY=//p' | head -n 1)"
unset MINT_OUT
[ -n "$TOKEN_KEY" ] || die "ak shell ran but printed no token key. Nothing was written to Vault."

step "Writing $VAULT_PATH (api_token)"
# kv put replaces the whole secret; this path holds only api_token and owner, so nothing is lost.
printf '%s' "$TOKEN_KEY" | vault kv put "$VAULT_PATH" api_token=- authentik_user="$AUTHENTIK_USER" token_identifier="$TOKEN_ID" >/dev/null \
  || die "vault kv put failed. The token exists in Authentik; a re-run deletes it and mints another."
unset TOKEN_KEY

step "Proving the stored token against the Authentik API"
STORED="$(vault kv get -field=api_token "$VAULT_PATH")"
[ -n "$STORED" ] || die "Vault returned an empty api_token after the write."
# The header goes in through curl's config on stdin, so the token is not in a process list.
# A named agent: Cloudflare blocks the default Python and some curl agents with error 1010.
CODE="$(printf 'header = "Authorization: Bearer %s"\n' "$STORED" | curl -sS --config - -m 30 \
  -A "petedio-seed-authentik-api-token" -o /dev/null -w '%{http_code}' "$AUTHENTIK_URL/api/v3/admin/version/")" \
  || die "could not reach $AUTHENTIK_URL."
unset STORED
case "$CODE" in
  200) printf 'Authentik accepted the stored token: HTTP 200 on /api/v3/admin/version/.\n' ;;
  401|403) die "Authentik answered HTTP $CODE to the token it just minted. The key in Vault is not usable." ;;
  *) die "unexpected HTTP $CODE from $AUTHENTIK_URL; the token was not proven." ;;
esac

printf '\n\033[32mSeeded %s (api_token, user %s). No secret was printed.\033[0m\n' "$VAULT_PATH" "$AUTHENTIK_USER"
printf 'The token expires in %s hours. Next: ./scripts/seed-vault-oidc.sh\n' "$MINT_HOURS"
