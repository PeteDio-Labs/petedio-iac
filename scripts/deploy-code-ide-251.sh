#!/usr/bin/env bash
# deploy-code-ide-251.sh — read the coding-interview deploy key from Vault with YOUR Vault token and
# run services/configure-code-ide.yml against code-ide-251 (PET-1056).
#
#   kv/coding-interview/deploy-key -> private_key   (seeded by the Mac, PET-1056)
#
# The key reaches the play as an extra var in a 0700 temp directory that the script deletes on exit,
# and never on argv. The container holds no Vault credential: it receives the one key file, 0600,
# owned by root and unreadable by the IDE user. A missing key is a hard stop, because the play would otherwise report a
# green run with no clone.
#
#   ./scripts/deploy-code-ide-251.sh [extra ansible-playbook args, such as --check --diff]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ANSIBLE_DIR="$REPO_ROOT/ansible"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

step() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die() { printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }

for t in vault jq ansible-playbook; do command -v "$t" >/dev/null || die "$t not in PATH"; done
# Prefer the narrow step token (scripts/mint-mac-step-token.sh) over a saved root login.
if [ -z "${VAULT_TOKEN:-}" ] && [ -s "$HOME/.vault-token-mac-steps" ]; then
  VAULT_TOKEN="$(cat "$HOME/.vault-token-mac-steps")"; export VAULT_TOKEN
  echo "  using the step token in ~/.vault-token-mac-steps"
fi
vault token lookup >/dev/null 2>&1 || die "no usable Vault token. Log in with 'vault login' or set VAULT_TOKEN, then run again."

step "Reading the deploy key from Vault"
KEY="$(vault kv get -field=private_key kv/coding-interview/deploy-key 2>/dev/null)" \
  || die "kv/coding-interview/deploy-key is unreadable. Is Vault sealed, or does your token lack read?"
case "$KEY" in *"BEGIN OPENSSH PRIVATE KEY"*) ;; *) die "the Vault value is not an OpenSSH private key." ;; esac
echo "  private_key: present ($(printf '%s' "$KEY" | wc -c | tr -d ' ') characters)"
export KEY

umask 077
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
jq -n '{code_ide_deploy_key: env.KEY}' > "$TMP/extra.json"
unset KEY

step "Running services/configure-code-ide.yml"
cd "$ANSIBLE_DIR"
ansible-playbook playbooks/services/configure-code-ide.yml -e "@$TMP/extra.json" "$@"

step "Done"
echo "  Run it again: a converged host reports changed=0. Then open https://code.pdlab.dev."
echo "  The health check must print: coder reaches Vault: no / coder reaches pve03: no / coder reaches Ollama: yes."
echo "  A run that fails there stops before this line, so a missing line is a failure."
