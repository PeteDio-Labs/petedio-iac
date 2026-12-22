#!/usr/bin/env bash
# seed-llm-feeds.sh: run three waiting llm-gateway seed scripts in one go. Pedro runs it on the Mac.
#
# WHAT IT RUNS, in order (they patch the same Vault path, so never in parallel)
#   1. seed-warehouse-kafka.sh            the warehouse Kafka login for the call feed (PET-1255)
#   2. seed-llm-proposal-token.sh         the n8n bearer for POST /v1/proposals (PET-1272)
#   3. seed-llm-caller-tokens.sh recall   Recall's own gateway bearer, copied to kv/services/search-thalamus (ask_token)
# Each script is safe to rerun and states what it wrote. The first failure stops the run.
#
# AFTER IT: deploy pete-bot, so llm-gateway reads the three values.
#
#   Vault token: a tagged one, as each script asks:
#     bash scripts/mint-root-change-token.sh CHG-0013 PET-1255
#     VAULT_TOKEN="$(cat ~/.vault-token-root-change)" ./scripts/seed-llm-feeds.sh
#
# Usage: ./scripts/seed-llm-feeds.sh
set -euo pipefail

case "${1:-}" in
  "") ;;
  -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
  *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
"$SCRIPT_DIR/seed-warehouse-kafka.sh"
"$SCRIPT_DIR/seed-llm-proposal-token.sh"
"$SCRIPT_DIR/seed-llm-caller-tokens.sh" recall
printf '\nAll three seeded. Next: deploy pete-bot.\n'
