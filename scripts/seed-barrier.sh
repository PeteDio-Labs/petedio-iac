#!/usr/bin/env bash
# seed-barrier.sh: write Barrier's three secrets to kv/services/barrier (PET-1280).
#
# NO CLAUDE SESSION RUNS THIS SCRIPT. Pedro runs it with his own Vault login.
#
#   seed-barrier.sh seed                  mint muse_token, copy tracerr's read token, write the first
#                                         permission list; refuses if the path exists
#   seed-barrier.sh rotate                replace muse_token only
#   seed-barrier.sh grant media <read|off>
#                                         turn media reads on or off. Other services join this command
#                                         when the role renders their logins (PET-1283): Barrier does
#                                         not start with a grant whose login is missing.
#   seed-barrier.sh show                  print the permission list (no tokens)
#
# `seed` also creates tracerr's caller `barrier` with mtrace-caller-token.sh when it is missing. That
# caller is not in mtrace_write_callers, so it can read and cannot change anything.
# No token reaches argv, stdout or stderr. After any change, redeploy: docs/runbooks/barrier.md.
# To hand Muse the key: vault kv get -field=muse_token kv/services/barrier | pbcopy
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"
KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
SECRET_PATH="kv/services/barrier"
DASHBOARD_PATH="kv/services/media/dashboard"
# A JSON string that reaches jq through the environment, so the quotes are meant literally.
# shellcheck disable=SC2089
FIRST_GRANTS='{"muse":{"media":"read"}}'
SERVICES="media"

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
usage() { die "usage: $(basename "$0") seed | rotate | show | grant media <read|off>"; }

ACTION="${1:-}"
case "$ACTION" in
  seed|rotate|show) [ $# -eq 1 ] || usage ;;
  grant)
    [ $# -eq 3 ] || usage
    case " $SERVICES " in *" $2 "*) ;; *) usage ;; esac
    case "$3" in read|off) ;; *) usage ;; esac
    ;;
  *) usage ;;
esac

for t in vault jq openssl; do command -v "$t" >/dev/null || die "$t not in PATH."; done
if [ -z "${VAULT_TOKEN:-}" ]; then
  if [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
    VAULT_TOKEN="$(security find-generic-password -s "$KEYCHAIN_ITEM" -w 2>/dev/null || true)"
  else
    echo "PET-1060: scripts no longer read the saved root token from the Keychain by default. Set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh, or set VAULT_ALLOW_KEYCHAIN_ROOT=1 for this run." >&2
  fi
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no Vault token: set VAULT_TOKEN or add the Keychain item $KEYCHAIN_ITEM."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "Vault token invalid or Vault unreachable."

# Only "no value found" means the path is new. Any other failure (permission, Vault down) stops here.
ERRF="$(mktemp)"; trap 'rm -f "$ERRF"' EXIT
if ! EXISTING="$(vault kv get -format=json "$SECRET_PATH" 2>"$ERRF")"; then
  grep -q "No value found" "$ERRF" || die "cannot read $SECRET_PATH: $(head -c 200 "$ERRF")"
  EXISTING='{}'
fi
has_data() { printf '%s' "$EXISTING" | jq -e '.data.data' >/dev/null 2>&1; }
version() { printf '%s' "$EXISTING" | jq -r '.data.metadata.version'; }

read_back() {
  vault kv get -format=json "$SECRET_PATH" | jq -r '
    "version: \(.data.metadata.version)",
    (.data.data | to_entries[] | select(.key != "grants") | "  \(.key): \(.value | length) characters"),
    "  grants: \(.data.data.grants)"'
}

case "$ACTION" in
  show)
    has_data || die "$SECRET_PATH does not exist. Run seed first."
    printf '%s' "$EXISTING" | jq -r '.data.data.grants'
    exit 0
    ;;
  rotate)
    has_data || die "$SECRET_PATH does not exist. Run seed first."
    NEW="$(openssl rand -hex 32 | tr -d '\n')"; export NEW
    jq -n '{muse_token: env.NEW}' | vault kv patch -format=json "-cas=$(version)" "$SECRET_PATH" - >/dev/null
    unset NEW
    ;;
  grant)
    has_data || die "$SECRET_PATH does not exist. Run seed first."
    NEW="$(printf '%s' "$EXISTING" | jq -ce --arg s "$2" --arg l "$3" '.data.data.grants | fromjson | .muse[$s] = $l')" \
      || die "the stored permission list is not JSON."
    export NEW
    jq -n '{grants: env.NEW}' | vault kv patch -format=json "-cas=$(version)" "$SECRET_PATH" - >/dev/null
    unset NEW
    ;;
  seed)
    has_data && die "$SECRET_PATH already exists. Use rotate or grant."
    if ! DASHBOARD="$(vault kv get -format=json "$DASHBOARD_PATH" 2>"$ERRF")"; then
      die "cannot read $DASHBOARD_PATH: $(head -c 200 "$ERRF")"
    fi
    if ! printf '%s' "$DASHBOARD" | jq -e '.data.data.token_barrier' >/dev/null 2>&1; then
      "$SCRIPT_DIR/mtrace-caller-token.sh" create barrier >/dev/null
      DASHBOARD="$(vault kv get -format=json "$DASHBOARD_PATH")"
    fi
    MTRACE="$(printf '%s' "$DASHBOARD" | jq -er '.data.data.token_barrier')" || die "token_barrier is missing from $DASHBOARD_PATH."
    MUSE="$(openssl rand -hex 32 | tr -d '\n')"
    # shellcheck disable=SC2090
    export MTRACE MUSE FIRST_GRANTS
    jq -n '{muse_token: env.MUSE, mtrace_token: env.MTRACE, grants: env.FIRST_GRANTS}' \
      | vault kv put -format=json -cas=0 "$SECRET_PATH" - >/dev/null
    unset MTRACE MUSE
    ;;
esac

read_back
case "$ACTION" in
  seed) echo "Next: redeploy tracerr (scripts/deploy-media-dash.sh), then deploy Barrier." ;;
  *) echo "Next: deploy Barrier again. The change is live only after that." ;;
esac
