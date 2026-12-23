#!/usr/bin/env bash
# deploy-pete-bot.sh — build pete-bot and install it on media-dash-237 (PET-375).
#
# ⚠ WHY A SCRIPT. Rule 6: the play is the declaration, and this only carries the two
# things it cannot. The binary is compiled from a sibling clone that Terraform and
# Ansible have no view of, and the secrets live in Vault behind a privileged read that
# a play cannot perform for itself.
#
# ⚠ ONE VAULT PATH. Every credential pete-bot uses is at kv/services/pete-bot. It no
# longer reads kv/services/media/dashboard, because it no longer calls tracerr (PET-518).
#
# Usage:
#   ./scripts/deploy-pete-bot.sh              # build, then deploy
#   ./scripts/deploy-pete-bot.sh --check      # ansible dry run
#   ./scripts/deploy-pete-bot.sh --no-build   # deploy the binary already in dist/
set -euo pipefail

BUILD=1
ANSIBLE_ARGS=()
for arg in "$@"; do
  case "$arg" in
    --no-build) BUILD=0 ;;
    --check) ANSIBLE_ARGS+=(--check) ;;
    -h|--help) printf 'usage: %s [--check] [--no-build]\n' "${0##*/}"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$arg" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ANSIBLE_DIR="$REPO_ROOT/ansible"
SRC="${PETE_BOT_SRC:-$REPO_ROOT/../pete-bot}"
BIN="$SRC/dist/pete-bot"
LAB_BIN="$SRC/dist/lab-agent"
DOCTOR_BIN="$SRC/dist/media-doctor"
# llm-gateway (repo PeteDio-Labs/thalamus), the model gateway (PET-964). Built and installed only when kv/services/llm-gateway is seeded.
LLM_SRC="${LLM_GATEWAY_SRC:-$REPO_ROOT/../llm-gateway}"
LLM_BIN="$LLM_SRC/dist/petedio-llm"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }

for t in vault ansible-playbook python3; do command -v "$t" >/dev/null || die "$t not in PATH."; done
[ -d "$SRC" ] || die "pete-bot clone not found at $SRC (set PETE_BOT_SRC)."
# ⚠ Check bun only when we intend to build. --no-build exists so a machine without bun
# can still deploy an artifact someone else compiled.
[ "$BUILD" = "1" ] && { command -v bun >/dev/null || die "bun not in PATH (or pass --no-build)."; }

# ⚠ A STALE CLONE SHIPS OLD CODE AND EXITS 0 (PET-859). The binary is built from whatever
# $SRC holds, so a clone behind origin/main deployed code from before two merged PRs, and
# the live lab MCP then answered "unknown tool". Build only from a tree that contains
# origin/main. A failed fetch stops the deploy: "could not check" is not "up to date".
if [ "$BUILD" = "1" ]; then
  step "Source freshness"
  git -C "$SRC" fetch --quiet origin main || die "cannot fetch origin/main in $SRC, so I cannot tell whether it is current."
  git -C "$SRC" merge-base --is-ancestor origin/main HEAD \
    || die "$SRC ($(git -C "$SRC" rev-parse --short HEAD)) does not contain origin/main ($(git -C "$SRC" rev-parse --short origin/main)). Run git pull --ff-only there, or pass --no-build."
  printf 'building %s, which contains origin/main (%s)\n' "$(git -C "$SRC" rev-parse --short HEAD)" "$(git -C "$SRC" rev-parse --short origin/main)"
fi

step "Credentials"
# The Vault token comes from $VAULT_TOKEN, else the macOS Keychain. The script never
# prompts for it, so a paste never lands in a terminal's scrollback.
if [ -z "${VAULT_TOKEN:-}" ] && command -v security >/dev/null; then
  if [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
    VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
  else
    echo "PET-1060: scripts no longer read the saved root token from the Keychain by default. Set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh, or set VAULT_ALLOW_KEYCHAIN_ROOT=1 for this run." >&2
  fi
fi
[ -n "${VAULT_TOKEN:-}" ] \
  || die "no VAULT_TOKEN and no Keychain item '$VAULT_TOKEN_KEYCHAIN_ITEM'. Export VAULT_TOKEN, then run this again."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 \
  || die "the Vault token is invalid, or Vault is sealed. Run scripts/pet-secrets doctor."

# ⚠ ONE READ OF THE WHOLE PATH. A per-field `vault kv get ... || true` turns a 403, a
# timeout or a sealed Vault into "this optional field is absent", and the deploy then
# ships the bot with that feature quietly off. A failed read stops here instead, and an
# optional field is empty only when the path really lacks it.
SNAPSHOT="$(vault kv get -format=json kv/services/pete-bot 2>/dev/null)" \
  || die "cannot read kv/services/pete-bot. Run scripts/pet-secrets doctor."
# field NAME prints one field of $SNAPSHOT. The value reaches python through the
# environment, never argv, and returns into a variable.
field(){ SNAPSHOT="$SNAPSHOT" python3 -c '
import json, os, sys
print((json.loads(os.environ["SNAPSHOT"])["data"]["data"] or {}).get(sys.argv[1], ""))' "$1"; }
need(){ local v; v="$(field "$1")"; [ -n "$v" ] || die "kv/services/pete-bot has no field '$1'."; printf '%s' "$v"; }
PB_TOKEN="$(need discord_token)"
PB_CLIENT="$(need discord_client_id)"
PB_OWNER="$(need owner_user_id)"
PB_BEARER="$(need alert_bearer_token)"
# Required (PET-584): the bearer notify-pedro sends to /v1/notify. To mint it, run
# scripts/seed-pete-bot-notify-token.sh.
PB_NOTIFY_BEARER="$(need notify_bearer_token)"
# Optional (PET-395): the token /update dispatches with. Absent leaves /update saying it
# is not configured, rather than failing the whole deploy.
PB_UPDATES_TOKEN="$(field github_updates_token)"
# Optional (PET-1069): the restart card's App. All three, or the card stays off. To seed them, run
# scripts/seed-pete-bot-lab-restart-app.sh. They must travel with every deploy: the play rewrites the env file.
PB_LAB_RESTART_APP_ID="$(field lab_restart_app_id)"
PB_LAB_RESTART_INSTALLATION_ID="$(field lab_restart_installation_id)"
PB_LAB_RESTART_APP_PEM="$(field lab_restart_app_pem)"
# Optional (PET-645): the merge desk's App. All three, or the desk stays off. To seed them,
# run scripts/seed-pete-bot-desk-app.sh.
PB_DESK_APP_ID="$(field desk_app_id)"
PB_DESK_INSTALLATION_ID="$(field desk_installation_id)"
PB_DESK_APP_PEM="$(field desk_app_pem)"
# Optional (PET-701): a read-only Plane token for the scheduled reports. With it and the desk
# App, the reports turn on. scripts/seed-pete-bot-plane-key.sh writes it.
PB_PLANE_API_KEY="$(field plane_api_key)"
# Optional: the bearer for /v1/codex-review and lab-agent's Codex tools. scripts/seed-pete-bot-codex-review-token.sh
# writes it. Absent leaves both off.
PB_CODEX_REVIEW_BEARER="$(field codex_review_bearer_token)"
# Optional (PET-1032): the token that starts the patch windows on time. scripts/seed-pete-bot-windows-token.sh
# writes it. Absent leaves the dispatcher off, and the only start is a schedule run GitHub starts hours late.
PB_WINDOWS_TOKEN="$(field windows_token)"
unset SNAPSHOT

# Optional (PET-670): lab-agent's two paths, read whole, like the one above. A path Vault
# reports absent leaves lab-agent off. Any other failure stops here, so a sealed Vault never
# reads as "not seeded". The play refuses some lab-agent values without the rest.
# read_optional PATH prints the path's JSON, or nothing when Vault says it is absent.
read_optional(){
  local out err
  if out="$(vault kv get -format=json "$1" 2>/dev/null)"; then printf '%s' "$out"; return 0; fi
  err="$(vault kv get "$1" 2>&1 >/dev/null || true)"
  case "$err" in
    "No value found at "*) return 0 ;;
    *) die "cannot read $1: $(printf '%s' "$err" | tr -s '\n' ' ' | cut -c1-200)" ;;
  esac
}
# Optional (CHG-0014): the Synapse bot's token, from its own path. scripts/seed-synapse-bot-token.sh writes it. Absent
# leaves every hub page on Reflex's own bot. It must arrive here too: the play rewrites the env from its extra vars.
SNAPSHOT="$(read_optional kv/services/synapse-bot)"
PB_SYNAPSE_BOT_TOKEN="$(field bot_token 2>/dev/null || true)"
SNAPSHOT="$(read_optional kv/services/lab-agent)"
LAB_ASK="$(field ask_token 2>/dev/null || true)"
LAB_VAULT_TOKEN="$(field vault_token 2>/dev/null || true)"
SNAPSHOT="$(read_optional kv/services/lab-agent-pve)"
LAB_PVE_ID="$(field token_id 2>/dev/null || true)"
LAB_PVE_SECRET="$(field secret 2>/dev/null || true)"
LAB_PVE_ENDPOINT="$(field endpoint 2>/dev/null || true)"
LAB_PVE_CA="$(field ca_pem 2>/dev/null || true)"
# The vault repo is private and deploy keys are disabled org-wide, so lab-agent reads it
# with the read-only petedio-workspace-mirror App, as petedio-search does (PET-542).
SNAPSHOT="$(read_optional kv/services/claude-workspace-mirror)"
LAB_GH_APP_ID="$(field app_id 2>/dev/null || true)"
LAB_GH_INSTALL_ID="$(field installation_id 2>/dev/null || true)"
LAB_GH_APP_PEM="$(field app_pem 2>/dev/null || true)"
# Optional (PET-672): the Plane token for get_plane_item. Absent leaves the tool off.
SNAPSHOT="$(read_optional kv/services/lab-agent-plane)"
LAB_PLANE_TOKEN="$(field token 2>/dev/null || true)"
# Optional (PET-745): the petedio-search bearer for search_knowledge. Absent leaves the tool off.
SNAPSHOT="$(read_optional kv/services/lab-agent-search)"
LAB_SEARCH_TOKEN="$(field token 2>/dev/null || true)"
# Optional (PET-1158): Hippocampus's `claude` bearer for the lab MCP journal tools. Absent leaves them off.
SNAPSHOT="$(read_optional kv/services/hippocampus)"
LAB_HIPPOCAMPUS_TOKEN="$(field token_claude 2>/dev/null || true)"
LAB_HIPPOCAMPUS_TIDY_TOKEN="$(field token_tidy 2>/dev/null || true)"
# Optional (PET-869): the media assistant's tracerr caller token and Bazarr key. Absent leaves it off.
SNAPSHOT="$(read_optional kv/services/lab-agent-media)"
LAB_MTRACE_TOKEN="$(field mtrace_token 2>/dev/null || true)"
LAB_BAZARR_KEY="$(field bazarr_key 2>/dev/null || true)"
# Optional (PET-976): media-doctor's bearer and its own read-only tracerr caller token. Absent leaves it uninstalled.
SNAPSHOT="$(read_optional kv/services/lab-agent-doctor)"
DOCTOR_TOKEN="$(field token 2>/dev/null || true)"
DOCTOR_TRACERR_TOKEN="$(field tracerr_token 2>/dev/null || true)"
# Optional (PET-964): the model gateway's bearer. Absent leaves it uninstalled and lab-agent asking Ollama direct.
SNAPSHOT="$(read_optional kv/services/llm-gateway)"
LLM_TOKEN="$(field ask_token 2>/dev/null || true)"
# Optional (llm-gateway#5): the gateway's Vault login. Both present turns its hosted Anthropic lanes on.
# Optional (thalamus#16): per-caller bearers for the model doors, `name=token,...`. Absent leaves the doors off.
LLM_DOOR_TOKENS="$(field door_tokens 2>/dev/null || true)"
# Optional (PET-1209): the bearer the gateway sends to the image shim on the laptop. Absent leaves the image door off.
LLM_IMAGE_TOKEN="$(field image_token 2>/dev/null || true)"
# Optional (thalamus#11, PET-1080): per-caller bearers for /v1/ask and the other service routes, `name=token,...`.
LLM_CALLER_TOKENS="$(field caller_tokens 2>/dev/null || true)"
# Optional (CHG-0031): the bearer for POST /v1/proposals. Absent leaves the route off.
LLM_PROPOSAL_TOKENS="$(field proposal_tokens 2>/dev/null || true)"
# Optional (CHG-0013): the warehouse Kafka login for the call feed. Absent leaves the feed off.
LLM_KAFKA_PASSWORD="$(field warehouse_kafka_password 2>/dev/null || true)"
LLM_VAULT_ROLE_ID="$(field vault_role_id 2>/dev/null || true)"
LLM_VAULT_SECRET_ID="$(field vault_secret_id 2>/dev/null || true)"
# Optional (PET-1082): the Qwen Code CLI's bearer for POST /v1/chat/completions, on its own path so a laptop-side token reads it
# without reaching ask_token. Absent leaves the coder route closed.
SNAPSHOT="$(read_optional kv/services/llm-gateway-coder)"
LLM_CODER_TOKEN="$(field token 2>/dev/null || true)"
# Optional (PET-1077): the lab MCP's own bearer for the gateway's embedding and Whisper doors. Absent leaves embed and transcribe out.
SNAPSHOT="$(read_optional kv/services/llm-gateway-mcp-lab)"
LAB_LLM_DOOR_TOKEN="$(field token 2>/dev/null || true)"
# The same bearer from the key manager (PET-986), which wins when it exists. pete-bot's deploy.yml reads the two
# paths in this order too, so a Mac deploy and a CI deploy hand the play the same value.
SNAPSHOT="$(read_optional kv/callers/internal/llm-gateway-shared)"
LLM_SHARED_TOKEN="$(field token 2>/dev/null || true)"
LLM_TOKEN_SOURCE="kv/services/llm-gateway ask_token (fallback; the key manager path is not minted)"
if [ -n "$LLM_SHARED_TOKEN" ]; then LLM_TOKEN="$LLM_SHARED_TOKEN"; LLM_TOKEN_SOURCE="kv/callers/internal/llm-gateway-shared (key manager)"; fi
unset SNAPSHOT LLM_SHARED_TOKEN
echo "  resolved the 5 required values"
if [ -n "$PB_DESK_APP_ID" ] && [ -n "$PB_DESK_INSTALLATION_ID" ] && [ -n "$PB_DESK_APP_PEM" ]; then
  echo "  merge desk: App present"
else
  echo "  merge desk: the App is not seeded, so the desk stays off"
fi
if [ -n "$PB_PLANE_API_KEY" ]; then
  echo "  scheduled reports: Plane key present, so they run once the desk App is also present"
else
  echo "  scheduled reports: no plane_api_key, so they stay off (run scripts/seed-pete-bot-plane-key.sh)"
fi
if [ -n "$LAB_PLANE_TOKEN" ]; then
  echo "  lab-agent: Plane token present, so get_plane_item is offered"
else
  echo "  lab-agent: kv/services/lab-agent-plane is not seeded, so get_plane_item is off"
fi
if [ -n "$LAB_SEARCH_TOKEN" ]; then
  echo "  lab-agent: search token present, so search_knowledge is offered"
else
  echo "  lab-agent: kv/services/lab-agent-search is not seeded, so search_knowledge is off"
fi
if [ -n "$LAB_HIPPOCAMPUS_TOKEN" ]; then
  echo "  lab MCP: Hippocampus token present, so catch_up and the journal tools are offered"
else
  echo "  lab MCP: kv/services/hippocampus is not seeded, so the journal tools are off"
fi
if [ -n "$LAB_MTRACE_TOKEN" ]; then
  echo "  media assistant: mtrace token present, so POST /v1/media/ask and the DM handler are on"
else
  echo "  media assistant: kv/services/lab-agent-media has no mtrace_token, so it is off (run scripts/seed-lab-agent-media.sh)"
fi
if [ -n "$LAB_BAZARR_KEY" ]; then
  echo "  media assistant: Bazarr key present, so the subtitle tools are offered"
else
  echo "  media assistant: no bazarr_key, so there are no subtitle tools"
fi
if [ -n "$PB_UPDATES_TOKEN" ]; then
  echo "  /update: token present"
else
  echo "  /update: no github_updates_token, so /update will say it is not configured"
fi
if [ -n "$LLM_TOKEN" ]; then
  echo "  llm-gateway: token present from $LLM_TOKEN_SOURCE, so the play installs it and points lab-agent and pete-bot at it"
else
  echo "  llm-gateway: kv/services/llm-gateway is not seeded, so it stays off (run scripts/seed-llm-gateway.sh)"
fi
if [ -n "$LLM_TOKEN" ] && [ -n "$LLM_VAULT_ROLE_ID" ] && [ -n "$LLM_VAULT_SECRET_ID" ]; then
  echo "  llm-gateway: Vault login present, so the hosted Anthropic lanes switch on and it reads the key itself"
else
  echo "  llm-gateway: no Vault login, so the hosted Anthropic lanes stay off (run scripts/seed-llm-gateway-anthropic.sh)"
fi
if [ -n "$LAB_ASK" ] && [ -n "$LAB_PVE_SECRET" ]; then
  echo "  lab-agent: both paths seeded, so the play installs it"
else
  echo "  lab-agent: kv/services/lab-agent and kv/services/lab-agent-pve are not both seeded, so it stays off"
fi

if [ "$BUILD" = "1" ]; then
  step "Build the standalone binary"
  # 237 has neither node nor bun and 512 MB of RAM, so it gets one file and owns no
  # runtime. linux-x64 explicitly: this builds on an arm64 Mac and an x64 runner, and
  # the target is amd64 either way. An arm64 binary installs cleanly and never executes.
  ( cd "$SRC" && bun install --frozen-lockfile >/dev/null && bun run build:binary >/dev/null )
  [ -x "$BIN" ] || die "build produced no $BIN."
  file "$BIN" | grep -qi 'x86-64\|x86_64' || die "built binary is not x86-64 — check the --target."
  printf '  %s (%s)\n' "$BIN" "$(du -h "$BIN" | cut -f1)"
  # lab-agent is a second entrypoint in the same repo (PET-669), built the same way.
  if [ -n "$LAB_ASK" ]; then
    ( cd "$SRC" && bun run build:lab-binary >/dev/null )
    [ -x "$LAB_BIN" ] || die "build produced no $LAB_BIN."
    file "$LAB_BIN" | grep -qi 'x86-64\|x86_64' || die "built lab-agent binary is not x86-64 — check the --target."
    printf '  %s (%s)\n' "$LAB_BIN" "$(du -h "$LAB_BIN" | cut -f1)"
  fi
  # media-doctor is a third entrypoint in the same repo (PET-976), built the same way.
  if [ -n "$DOCTOR_TOKEN" ]; then
    ( cd "$SRC" && bun run build:doctor-binary >/dev/null )
    [ -x "$DOCTOR_BIN" ] || die "build produced no $DOCTOR_BIN."
    file "$DOCTOR_BIN" | grep -qi 'x86-64\|x86_64' || die "built media-doctor binary is not x86-64 — check the --target."
    printf '  %s (%s)\n' "$DOCTOR_BIN" "$(du -h "$DOCTOR_BIN" | cut -f1)"
  fi
  # The model gateway is its own repo (PET-964), built the same way.
  if [ -n "$LLM_TOKEN" ]; then
    [ -f "$LLM_SRC/package.json" ] || die "kv/services/llm-gateway is seeded, but there is no llm-gateway clone at $LLM_SRC. Set LLM_GATEWAY_SRC."
    # The same freshness rule as $SRC (PET-859). A clone from before llm-gateway#2 builds and passes /health,
    # but has no /v1/chat and binds every interface, so check the tree and not only the build.
    git -C "$LLM_SRC" fetch --quiet origin main || die "cannot fetch origin/main in $LLM_SRC, so I cannot tell whether it is current."
    git -C "$LLM_SRC" merge-base --is-ancestor origin/main HEAD \
      || die "$LLM_SRC ($(git -C "$LLM_SRC" rev-parse --short HEAD)) does not contain origin/main ($(git -C "$LLM_SRC" rev-parse --short origin/main)). Run git pull --ff-only there."
    grep -q '/v1/chat' "$LLM_SRC/src/app.ts" && grep -q 'LLM_BIND' "$LLM_SRC/src/index.ts" \
      || die "$LLM_SRC lacks /v1/chat or the loopback bind (llm-gateway#2), so it is too old to deploy."
    ( cd "$LLM_SRC" && bun install --frozen-lockfile >/dev/null && bun run build:binary >/dev/null )
    [ -x "$LLM_BIN" ] || die "build produced no $LLM_BIN."
    file "$LLM_BIN" | grep -qi 'x86-64\|x86_64' || die "built llm-gateway binary is not x86-64 — check the --target."
    printf '  %s (%s)\n' "$LLM_BIN" "$(du -h "$LLM_BIN" | cut -f1)"
  fi
else
  [ -x "$BIN" ] || die "--no-build given but no binary at $BIN."
  [ -z "$LLM_TOKEN" ] || [ -x "$LLM_BIN" ] || die "--no-build given but no llm-gateway binary at $LLM_BIN."
  [ -z "$DOCTOR_TOKEN" ] || [ -x "$DOCTOR_BIN" ] || die "--no-build given but no media-doctor binary at $DOCTOR_BIN."
  [ -z "$LAB_ASK" ] || [ -x "$LAB_BIN" ] || die "--no-build given but no lab-agent binary at $LAB_BIN."
fi

step "Deploy to media-dash-237"
umask 077
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
# JSON, not YAML: a Discord token carries dots and a base64 bearer can begin with a
# quote or contain a colon. Both are valid values and invalid bare YAML scalars. Values
# reach python through the ENVIRONMENT, never argv.
OUT="$TMP/extra.json" \
PB_TOKEN="$PB_TOKEN" PB_CLIENT="$PB_CLIENT" PB_OWNER="$PB_OWNER" \
PB_BEARER="$PB_BEARER" PB_NOTIFY_BEARER="$PB_NOTIFY_BEARER" BIN="$BIN" \
PB_UPDATES_TOKEN="$PB_UPDATES_TOKEN" \
PB_LAB_RESTART_APP_ID="$PB_LAB_RESTART_APP_ID" PB_LAB_RESTART_INSTALLATION_ID="$PB_LAB_RESTART_INSTALLATION_ID" PB_LAB_RESTART_APP_PEM="$PB_LAB_RESTART_APP_PEM" \
PB_DESK_APP_ID="$PB_DESK_APP_ID" PB_DESK_INSTALLATION_ID="$PB_DESK_INSTALLATION_ID" \
PB_DESK_APP_PEM="$PB_DESK_APP_PEM" PB_PLANE_API_KEY="$PB_PLANE_API_KEY" LAB_BIN="$LAB_BIN" \
LAB_ASK="$LAB_ASK" LAB_VAULT_TOKEN="$LAB_VAULT_TOKEN" \
LAB_GH_APP_ID="$LAB_GH_APP_ID" LAB_GH_INSTALL_ID="$LAB_GH_INSTALL_ID" LAB_GH_APP_PEM="$LAB_GH_APP_PEM" \
LAB_PVE_ID="$LAB_PVE_ID" LAB_PVE_SECRET="$LAB_PVE_SECRET" LAB_PVE_ENDPOINT="$LAB_PVE_ENDPOINT" \
LAB_PVE_CA="$LAB_PVE_CA" LAB_PLANE_TOKEN="$LAB_PLANE_TOKEN" LAB_SEARCH_TOKEN="$LAB_SEARCH_TOKEN" LAB_HIPPOCAMPUS_TOKEN="$LAB_HIPPOCAMPUS_TOKEN" LAB_HIPPOCAMPUS_TIDY_TOKEN="$LAB_HIPPOCAMPUS_TIDY_TOKEN" \
LAB_MTRACE_TOKEN="$LAB_MTRACE_TOKEN" LAB_BAZARR_KEY="$LAB_BAZARR_KEY" \
PB_CODEX_REVIEW_BEARER="$PB_CODEX_REVIEW_BEARER" PB_WINDOWS_TOKEN="$PB_WINDOWS_TOKEN" PB_SYNAPSE_BOT_TOKEN="$PB_SYNAPSE_BOT_TOKEN" \
LAB_LLM_DOOR_TOKEN="$LAB_LLM_DOOR_TOKEN" LLM_CODER_TOKEN="$LLM_CODER_TOKEN" LLM_TOKEN="$LLM_TOKEN" LLM_DOOR_TOKENS="$LLM_DOOR_TOKENS" LLM_IMAGE_TOKEN="$LLM_IMAGE_TOKEN" LLM_PROPOSAL_TOKENS="$LLM_PROPOSAL_TOKENS" LLM_CALLER_TOKENS="$LLM_CALLER_TOKENS" LLM_KAFKA_PASSWORD="$LLM_KAFKA_PASSWORD" LLM_BIN="$LLM_BIN" LLM_VAULT_ROLE_ID="$LLM_VAULT_ROLE_ID" LLM_VAULT_SECRET_ID="$LLM_VAULT_SECRET_ID" \
DOCTOR_TOKEN="$DOCTOR_TOKEN" DOCTOR_TRACERR_TOKEN="$DOCTOR_TRACERR_TOKEN" DOCTOR_BIN="$DOCTOR_BIN" \
python3 -c '
import json, os
json.dump({
    "pete_bot_binary_src":       os.environ["BIN"],
    "pete_bot_discord_token":    os.environ["PB_TOKEN"],
    "pete_bot_discord_client_id":os.environ["PB_CLIENT"],
    "pete_bot_owner_user_id":    os.environ["PB_OWNER"],
    "pete_bot_alert_bearer":     os.environ["PB_BEARER"],
    "pete_bot_notify_bearer":    os.environ["PB_NOTIFY_BEARER"],
    "pete_bot_codex_review_bearer": os.environ.get("PB_CODEX_REVIEW_BEARER", ""),
    "pete_bot_windows_token": os.environ.get("PB_WINDOWS_TOKEN", ""),
    "pete_bot_synapse_bot_token": os.environ.get("PB_SYNAPSE_BOT_TOKEN", ""),
    "pete_bot_github_updates_token": os.environ.get("PB_UPDATES_TOKEN", ""),
    "pete_bot_lab_restart_app_id":          os.environ.get("PB_LAB_RESTART_APP_ID", ""),
    "pete_bot_lab_restart_installation_id": os.environ.get("PB_LAB_RESTART_INSTALLATION_ID", ""),
    "pete_bot_lab_restart_app_pem":         os.environ.get("PB_LAB_RESTART_APP_PEM", ""),
    "pete_bot_desk_app_id":          os.environ.get("PB_DESK_APP_ID", ""),
    "pete_bot_desk_installation_id": os.environ.get("PB_DESK_INSTALLATION_ID", ""),
    "pete_bot_desk_app_pem":         os.environ.get("PB_DESK_APP_PEM", ""),
    "lab_agent_binary_src":          os.environ["LAB_BIN"],
    "lab_agent_ask_token":           os.environ.get("LAB_ASK", ""),
    "lab_agent_vault_token":         os.environ.get("LAB_VAULT_TOKEN", ""),
    "lab_agent_github_app_id":       os.environ.get("LAB_GH_APP_ID", ""),
    "lab_agent_github_installation_id": os.environ.get("LAB_GH_INSTALL_ID", ""),
    "lab_agent_github_app_pem":      os.environ.get("LAB_GH_APP_PEM", ""),
    "lab_agent_pve_token_id":        os.environ.get("LAB_PVE_ID", ""),
    "lab_agent_pve_token_secret":    os.environ.get("LAB_PVE_SECRET", ""),
    "lab_agent_pve_endpoint":        os.environ.get("LAB_PVE_ENDPOINT", ""),
    "lab_agent_pve_ca_pem":          os.environ.get("LAB_PVE_CA", ""),
    "pete_bot_plane_api_key":        os.environ.get("PB_PLANE_API_KEY", ""),
    "lab_agent_plane_token":         os.environ.get("LAB_PLANE_TOKEN", ""),
    "lab_agent_search_token":        os.environ.get("LAB_SEARCH_TOKEN", ""),
    "lab_agent_hippocampus_token": os.environ.get("LAB_HIPPOCAMPUS_TOKEN", ""),
    "lab_agent_hippocampus_tidy_token": os.environ.get("LAB_HIPPOCAMPUS_TIDY_TOKEN", ""),
    "lab_agent_mtrace_token":        os.environ.get("LAB_MTRACE_TOKEN", ""),
    "lab_agent_bazarr_key":          os.environ.get("LAB_BAZARR_KEY", ""),
    "llm_gateway_ask_token":         os.environ.get("LLM_TOKEN", ""),
    "llm_gateway_coder_tokens":      ("qwen-code=" + os.environ["LLM_CODER_TOKEN"]) if os.environ.get("LLM_CODER_TOKEN") else "",
    "llm_gateway_binary_src":        os.environ["LLM_BIN"] if os.environ.get("LLM_TOKEN") else "",
    "llm_gateway_proposal_tokens":   os.environ.get("LLM_PROPOSAL_TOKENS", "") if os.environ.get("LLM_TOKEN") else "",
    "llm_gateway_door_tokens":       os.environ.get("LLM_DOOR_TOKENS", "") if os.environ.get("LLM_TOKEN") else "",
    "llm_gateway_image_token":       os.environ.get("LLM_IMAGE_TOKEN", "") if os.environ.get("LLM_TOKEN") else "",
    "lab_agent_llm_door_token":      os.environ.get("LAB_LLM_DOOR_TOKEN", "") if os.environ.get("LLM_TOKEN") else "",
    "llm_gateway_caller_tokens":     os.environ.get("LLM_CALLER_TOKENS", "") if os.environ.get("LLM_TOKEN") else "",
    "llm_gateway_kafka_password":   os.environ.get("LLM_KAFKA_PASSWORD", "") if os.environ.get("LLM_TOKEN") else "",
    "llm_gateway_vault_role_id":     os.environ.get("LLM_VAULT_ROLE_ID", ""),
    "llm_gateway_vault_secret_id":   os.environ.get("LLM_VAULT_SECRET_ID", ""),
    "media_doctor_token":            os.environ.get("DOCTOR_TOKEN", ""),
    "media_doctor_tracerr_token":    os.environ.get("DOCTOR_TRACERR_TOKEN", ""),
    "media_doctor_binary_src":       os.environ["DOCTOR_BIN"] if os.environ.get("DOCTOR_TOKEN") else "",
}, open(os.environ["OUT"], "w"))
'

cd "$ANSIBLE_DIR"
ansible-playbook -i inventory/ playbooks/configure-pete-bot.yml -e "@$TMP/extra.json" "${ANSIBLE_ARGS[@]+"${ANSIBLE_ARGS[@]}"}"

step "Done"
cat <<'NOTE'
  pete-bot is on media-dash-237. It reaches Discord and GitHub outbound, and nothing
  new listens on the LAN.

  Check it with:
    ssh root@192.168.50.10 'pct exec 237 -- systemctl status pete-bot --no-pager'
NOTE
