#!/usr/bin/env bash
# deploy-media-dash.sh — build tracerr and deploy it to media-dash-237 (PET-355).
#
# The by-hand twin of petedio-media-control's deploy.yml: same playbook, same extra-vars,
# same Vault path. CI runs it on merge; this is how an operator validates a change first.
#
# It compiles the binary HERE and the playbook copies it. There is no build on the target,
# on purpose — petedio-media-iac's roles/seerr calls a build-from-source Node app "the
# single riskiest operation in this stack", and `bun build --compile` exists precisely so
# this deploy is a file copy and a systemd restart.
#
# Secrets are resolved from Vault and passed as an extra-vars FILE, never on argv.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
HOMELAB="$REPO_ROOT/environments/homelab"
SRC="${MEDIA_CONTROL_SRC:-$HOME/petedio/media-control}"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$HOMELAB/vault-ca.crt}"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }
for t in vault ansible-playbook bun python3; do command -v "$t" >/dev/null || die "$t not in PATH."; done
[ -d "$SRC" ] || die "No petedio-media-control checkout at $SRC (set MEDIA_CONTROL_SRC)."

step "Resolving Vault token"
if [ -z "${VAULT_TOKEN:-}" ]; then
  if [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
    VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
  else
    echo "PET-1060: scripts no longer read the saved root token from the Keychain by default. Set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh, or set VAULT_ALLOW_KEYCHAIN_ROOT=1 for this run." >&2
  fi
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no Vault token: set VAULT_TOKEN or add the Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM"
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "Vault token invalid / Vault unreachable."

step "Compiling the binary"
# ⚠ NAME THE TARGET. `bun build --compile` builds for the machine it runs on. From 247
# that is Linux x86_64 and matches 237 by luck; from the Mac it is a Mach-O arm64
# binary, which the playbook copied into place and systemd refused with
# `Exec format error` (PET-521). The package's build:linux script names the target.
# Don't append --target to `bun run build`: that script ends in `cp`, which takes the
# flag as its destination and fails with "Not a directory" (PET-976).
( cd "$SRC" && bun install --frozen-lockfile >/dev/null && bun run build:linux )
[ -x "$SRC/dist/mtrace" ] || die "bun run build produced no dist/mtrace."
file -b "$SRC/dist/mtrace" | grep -q '^ELF 64-bit.*x86-64' \
  || die "dist/mtrace is not a Linux x86-64 binary: $(file -b "$SRC/dist/mtrace")"
ls -lh "$SRC/dist/mtrace"

step "Reading kv/services/media/dashboard"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
umask 077
# Callers the key manager minted (kv/callers/internal/tracerr-<caller>, PET-978) win over a
# legacy token_<caller> field.
"$REPO_ROOT/scripts/internal-callers.sh" tracerr "$TMP/internal.json"
vault kv get -format=json kv/services/media/dashboard \
  | python3 -c '
import json, os, sys
d = json.load(sys.stdin)["data"]["data"]
missing = [k for k in ("ssh_private_key", "ssh_public_key") if not d.get(k)]
if missing:
    sys.exit("kv/services/media/dashboard is missing: " + ", ".join(missing) +
             " — run scripts/reseed-media-dash-vault.sh first.")

# One token per caller (PET-518): every token_<name> field maps to caller <name>. The
# legacy api_token maps to "pete-bot", unless token_pete-bot already exists — once
# scripts/mtrace-caller-token.sh mints a dedicated token, that one wins.
caller_tokens = {}
for key, value in d.items():
    if key.startswith("token_") and value:
        caller_tokens[key[len("token_"):]] = value
if d.get("api_token") and "pete-bot" not in caller_tokens:
    caller_tokens["pete-bot"] = d["api_token"]
caller_tokens.update(json.load(open(sys.argv[2])))

if not caller_tokens:
    sys.exit("kv/services/media/dashboard has no caller tokens (token_<name> fields, or "
             "the legacy api_token) — run scripts/mtrace-caller-token.sh create <name>.")

# An empty key must not pass silently: the play would skip installing it, and the CD deploy
# that reads it would later fail. ALLOW_NO_CD_KEY=1 deploys without it on purpose.
cd_pub = (d.get("deploy_ssh_public_key") or "").strip()
if not cd_pub and os.environ.get("ALLOW_NO_CD_KEY") != "1":
    sys.exit("kv/services/media/dashboard has no deploy_ssh_public_key. Run "
             "scripts/seed-media-dash-cd-key.sh, then run this again. "
             "ALLOW_NO_CD_KEY=1 skips the key on purpose.")

# JSON is valid YAML, so ansible reads this file as extra vars and the Mac needs no PyYAML.
json.dump({
    "media_dash_ssh_private_key": d["ssh_private_key"],
    "media_dash_ssh_public_key": d["ssh_public_key"],
    "mtrace_caller_tokens": caller_tokens,
    # Optional (PET-724): the public half of the media-dash-cd deploy key. Empty skips its tasks.
    # scripts/seed-media-dash-cd-key.sh writes it.
    "media_dash_cd_public_key": cd_pub,
}, open(sys.argv[1], "w"))
' "$TMP/extra.yml" "$TMP/internal.json"

step "Running configure-media-dash.yml"
cd "$REPO_ROOT/ansible"
ansible-playbook playbooks/configure-media-dash.yml \
  -e media_dash_binary_src="$SRC/dist/mtrace" \
  -e "@$TMP/extra.yml" \
  "$@"

step "Confirming the LAN bind refuses this controller"
# ⚠ THE MAC IS NOT IN mtrace_allow_sources. Only pete-pi-1 (192.168.50.4, the tailnet
# subnet router) is allowed, so a successful TCP connect from here means the allowlist
# did not load, not that everything is fine. The one exception: a controller that itself
# reaches the LAN through pete-pi-1 (for example, over the tailnet with pete-pi-1 as the
# subnet router) — that controller SHOULD see this "probe succeeded" failure, because it
# is indistinguishable on the wire from .4 itself.
#
# Portable background-and-kill instead of `timeout`: macOS's default bash ships with no
# timeout(1), but /dev/tcp is a bash builtin on both platforms.
mtrace_probe_open() {
  local host="$1" port="$2" secs="$3"
  ( exec 3<>"/dev/tcp/${host}/${port}" ) >/dev/null 2>&1 &
  local probe_pid=$!
  ( sleep "$secs"; kill -KILL "$probe_pid" >/dev/null 2>&1 ) &
  local killer_pid=$!
  local rc=0
  wait "$probe_pid" 2>/dev/null || rc=$?
  kill "$killer_pid" >/dev/null 2>&1 || true
  wait "$killer_pid" 2>/dev/null || true
  return "$rc"
}

# A controller whose route to 237 runs through a tunnel interface (utun on macOS,
# tailscale0 on Linux) arrives SNATed as .4, so the probe proves nothing from here.
# Say so rather than fail a deploy that worked (PET-521).
mtrace_route_if="$( { route -n get 192.168.50.237 2>/dev/null | awk '/interface:/ {print $2}'; } \
  || true)"
[ -n "$mtrace_route_if" ] || mtrace_route_if="$(ip route get 192.168.50.237 2>/dev/null \
  | awk '{for (i = 1; i < NF; i++) if ($i == "dev") print $(i + 1)}' || true)"
if [[ "$mtrace_route_if" == utun* || "$mtrace_route_if" == tailscale* ]]; then
  echo "  skipped: this controller reaches the LAN through $mtrace_route_if, so pete-pi-1"
  echo "  SNATs it to 192.168.50.4, which the allowlist accepts. Probe from a LAN host"
  echo "  outside mtrace_allow_sources to check the allowlist."
elif mtrace_probe_open 192.168.50.237 8237 5; then
  die "192.168.50.237:8237 accepted a TCP connection from this controller. Either the" \
      "allowlist did not load, or this controller reaches the LAN through pete-pi-1" \
      "(192.168.50.4) — the one caller mtrace_allow_sources permits."
else
  echo "  refused, as expected from a controller outside mtrace_allow_sources"
fi
