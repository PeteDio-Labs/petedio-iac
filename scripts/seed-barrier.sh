#!/usr/bin/env bash
# seed-barrier.sh: write Barrier's three secrets to kv/services/barrier (PET-1280).
#
# NO CLAUDE SESSION RUNS THIS SCRIPT. Pedro runs it with his own Vault login.
#
#   seed-barrier.sh seed                  mint muse_token, copy tracerr's read token, write the first
#                                         permission list; refuses if the path exists
#   seed-barrier.sh rotate                replace muse_token only
#   seed-barrier.sh add-reads             copy the logins for health, search, Plane and messages into
#                                         kv/services/barrier, and grant each one that has no setting yet.
#                                         A source that does not exist is skipped and named. Safe to rerun.
#   seed-barrier.sh grant <service> <level>
#                                         service: health, media, search, plane or journal. level: read or
#                                         off, and write for media and journal only. A grant needs its login first.
#   seed-barrier.sh show                  print the permission list (no tokens)
#
# `seed` also creates tracerr's caller `barrier` with mtrace-caller-token.sh when it is missing. That
# caller is in mtrace_write_callers for request_media only, so it cannot delete, replace or update.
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
SERVICES="health media search plane journal"

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
usage() { die "usage: $(basename "$0") seed | rotate | show | add-reads | grant <service> <read|write|off>"; }

ACTION="${1:-}"
case "$ACTION" in
  seed|rotate|show|add-reads) [ $# -eq 1 ] || usage ;;
  grant)
    [ $# -eq 3 ] || usage
    case " $SERVICES " in *" $2 "*) ;; *) usage ;; esac
    case "$3" in
      read|off) ;;
      write) case "$2" in media|journal) ;; *) die "only media and journal have a write level." ;; esac ;;
      *) usage ;;
    esac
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

# The field whose presence says a service's login is in place.
login_field() {
  case "$1" in
    health) echo pve_token_secret ;;
    media) echo mtrace_token ;;
    *) echo "$1_token" ;;
  esac
}

# Sets SOURCE to the path's JSON. A missing path returns 1; any other failure stops the script.
read_source() {
  if SOURCE="$(vault kv get -format=json "$1" 2>"$ERRF")"; then return 0; fi
  grep -q "No value found" "$ERRF" || die "cannot read $1: $(head -c 200 "$ERRF")"
  SOURCE='{}'
  return 1
}
source_has() { printf '%s' "$SOURCE" | jq -e --arg f "$1" '(.data.data[$f] // "") | length > 0' >/dev/null 2>&1; }
source_field() { printf '%s' "$SOURCE" | jq -r --arg f "$1" '.data.data[$f]'; }

# Adds one field to PATCH, a JSON object. The value travels through the environment, never argv.
add_field() { PATCH="$(printf '%s' "$PATCH" | V="$2" jq -c --arg k "$1" '. + {($k): env.V}')"; }

# Grants a service that has no setting yet. A service you turned off stays off.
add_grant() {
  GRANTS="$(printf '%s' "$GRANTS" | jq -ce --arg s "$1" --arg l "$2" 'if .muse | has($s) then . else .muse[$s] = $l end')" \
    || die "the stored permission list is not JSON."
}

# Is the permission list synced from the repo (PET-1282)? Only "No value found" means no.
synced() {
  if vault kv metadata get kv/services/barrier-grants >/dev/null 2>"$ERRF"; then return 0; fi
  grep -q "No value found" "$ERRF" || die "cannot tell whether the permission list is synced: $(head -c 200 "$ERRF")"
  return 1
}

add_reads() {
  PATCH='{}'
  GRANTS="$(printf '%s' "$EXISTING" | jq -r '.data.data.grants')"
  if read_source kv/services/barrier-pve && source_has secret; then
    add_field pve_url "$(source_field endpoint)"
    add_field pve_token_id "$(source_field token_id)"
    add_field pve_token_secret "$(source_field secret)"
    add_field pve_ca_pem "$(source_field ca_pem)"
    add_grant health read
  else
    echo "health: skipped. Mint Barrier's Proxmox token first: in ansible/, ansible-playbook playbooks/access/mint-pve-audit-token.yml -e pve_client=barrier"
  fi
  if read_source kv/services/search && source_has token_barrier; then
    add_field search_token "$(source_field token_barrier)"
    add_grant search read
  else
    echo "search: skipped. Run scripts/search-secrets.sh create barrier, then scripts/deploy-search.sh."
  fi
  # A copy of lab-agent's Plane key: both share its 120 calls a minute until Barrier has its own.
  if read_source kv/services/lab-agent-plane && source_has token; then
    add_field plane_token "$(source_field token)"
    add_grant plane read
  else
    echo "plane: skipped. kv/services/lab-agent-plane has no token."
  fi
  # The journal's `muse` caller reads and writes only the shared message space. Mint it once.
  if read_source kv/services/hippocampus; then
    if ! source_has token_muse; then
      T="$(openssl rand -hex 32 | tr -d '\n')"; export T
      jq -n '{token_muse: env.T}' \
        | vault kv patch -format=json "-cas=$(printf '%s' "$SOURCE" | jq -r '.data.metadata.version')" kv/services/hippocampus - >/dev/null
      unset T
      read_source kv/services/hippocampus
      echo "journal: minted token_muse. Deploy the journal before Barrier."
    fi
    add_field journal_token "$(source_field token_muse)"
    add_grant journal write
  else
    echo "journal: skipped. kv/services/hippocampus does not exist."
  fi
  add_field grants "$GRANTS"
  printf '%s' "$PATCH" | vault kv patch -format=json "-cas=$(version)" "$SECRET_PATH" - >/dev/null
  unset PATCH SOURCE
}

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
    if synced; then
      die "the permission list is synced from secrets/barrier-grants.yml (PET-1282). Edit that file and run keys.yml sync; grant has no effect."
    fi
    if [ "$3" != off ]; then
      printf '%s' "$EXISTING" | jq -e --arg f "$(login_field "$2")" '.data.data | has($f)' >/dev/null \
        || die "$2 has no login in $SECRET_PATH yet. Run add-reads first."
    fi
    NEW="$(printf '%s' "$EXISTING" | jq -ce --arg s "$2" --arg l "$3" '.data.data.grants | fromjson | .muse[$s] = $l')" \
      || die "the stored permission list is not JSON."
    export NEW
    jq -n '{grants: env.NEW}' | vault kv patch -format=json "-cas=$(version)" "$SECRET_PATH" - >/dev/null
    unset NEW
    ;;
  add-reads)
    has_data || die "$SECRET_PATH does not exist. Run seed first."
    add_reads
    if synced; then
      echo "NOTE: the logins are copied. The grants field is not the live list: give each new service a level in secrets/barrier-grants.yml and run keys.yml sync."
    fi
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
  seed|rotate) echo "Set kv/services/barrier's expiry date in secrets/register.yml to 90 days from today." ;;
esac
case "$ACTION" in
  seed) echo "Next: redeploy tracerr (scripts/deploy-media-dash.sh), then deploy Barrier." ;;
  *) echo "Next: deploy Barrier again. The change is live only after that." ;;
esac
