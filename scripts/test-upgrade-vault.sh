#!/usr/bin/env bash
# test-upgrade-vault.sh: drive scripts/upgrade-vault.sh against fake vault, ansible-playbook, curl
# and date. No network, no credentials. Runs in keys-check.yml.
#
# Each case names what must happen. A stop before the snapshot must leave no snapshot and run no
# play. A stop after it must name the snapshot. A pass must leave a non-empty snapshot, and a
# success is never printed over a failed read-back.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$HERE/upgrade-vault.sh"
[ -f "$SCRIPT" ] || { echo "test-upgrade-vault: no script at $SCRIPT"; exit 2; }
W="$(mktemp -d)"; trap 'rm -rf "$W"' EXIT
mkdir -p "$W/bin"

# Fake vault. FAKE_STATE_FILE holds the version the server reports, so the fake play can change it.
cat > "$W/bin/vault" <<'SH'
#!/usr/bin/env bash
printf 'vault %s\n' "$*" >> "$FAKE_LOG"
ver="$(cat "$FAKE_VERSION_FILE")"
case "$1 $2" in
  "token lookup") [ "${FAKE_TOKEN_DEAD_AFTER:-0}" = 1 ] && [ "$ver" != "${FAKE_OLD:-2.0.1}" ] && exit 2; exit 0 ;;
  "status -format=json")
    sealed=false; [ "${FAKE_SEALED:-0}" = 1 ] && sealed=true
    [ "${FAKE_STUCK_SEALED_AFTER:-0}" = 1 ] && [ "$ver" != "${FAKE_OLD:-2.0.1}" ] && sealed=true
    printf '{"sealed":%s,"type":"%s","version":"%s"}\n' "$sealed" "${FAKE_SEAL_TYPE:-awskms}" "$ver" ;;
  "policy list") printf 'default\nroot\nkeys-list\n'; [ "$ver" != "${FAKE_OLD:-2.0.1}" ] && [ "${FAKE_POLICY_LOST:-0}" = 1 ] && true ;;
  "auth list")
    if [ "$ver" != "${FAKE_OLD:-2.0.1}" ] && [ "${FAKE_AUTH_LOST:-0}" = 1 ]; then echo '{"token/":{}}'; else echo '{"token/":{},"oidc/":{}}'; fi ;;
  "secrets list") echo '{"kv/":{},"sys/":{}}' ;;
  "audit list") echo '{"file/":{}}' ;;
  "policy read")
    # Vault's CLI exits 2 for the built-in root policy: it has no stored body.
    [ "$3" = root ] && { echo "No policy named: root" >&2; exit 2; }
    [ "$ver" != "${FAKE_OLD:-2.0.1}" ] && [ "${FAKE_POLICY_BAD:-0}" = 1 ] && [ "$3" = keys-list ] && { echo "duplicate attribute" >&2; exit 2; }
    echo 'path "x" {}' ;;
  "read auth/oidc/config") echo ok ;;
  "operator raft")
    [ "${FAKE_SNAP_FAIL:-0}" = 1 ] && { echo "snapshot refused" >&2; exit 2; }
    if [ "${FAKE_SNAP_EMPTY:-0}" = 1 ]; then : > "$5"; else echo "SNAPSHOTDATA" > "$5"; fi ;;
  *) echo "unexpected vault $*" >&2; exit 1 ;;
esac
SH
cat > "$W/bin/ansible-playbook" <<'SH'
#!/usr/bin/env bash
printf 'ansible-playbook %s\n' "$*" >> "$FAKE_LOG"
[ "${FAKE_PLAY_FAIL:-0}" = 1 ] && exit 2
case "$*" in *"vault_target_version="*) ;; *) echo "no target version passed" >&2; exit 1 ;; esac
all="$*"
if [ "${FAKE_NO_CHANGE:-0}" != 1 ]; then v="${all##*vault_target_version=}"; echo "${v%% *}" > "$FAKE_VERSION_FILE"; fi
SH
cat > "$W/bin/curl" <<'SH'
#!/usr/bin/env bash
case "$*" in
  *"sys/seal-status"*) printf '%s' "${FAKE_C1:-200}" ;;
  *"sys/init"*) printf '%s' "${FAKE_C2:-404}" ;;
esac
SH
cat > "$W/bin/date" <<'SH'
#!/usr/bin/env bash
case "$*" in *"+%H%M"*) echo "${FAKE_HM:-0900}" ;; *) /bin/date "$@" ;; esac
SH
printf '#!/bin/sh\nexit 0\n' > "$W/bin/sleep"
chmod +x "$W/bin"/*

pass=0 fail=0 n=0
run() {  # <want pass|stop> <label> <args...> -- [VAR=value ...]
  want="$1"; label="$2"; shift 2
  args=(); while [ $# -gt 0 ] && [ "$1" != "--" ]; do args+=("$1"); shift; done
  [ "${1:-}" = "--" ] && shift
  n=$((n + 1)); : > "$W/log"; echo 2.0.1 > "$W/version"; rm -rf "$W/snaps"
  got=stop
  if out="$(env "$@" PATH="$W/bin:$PATH" FAKE_LOG="$W/log" FAKE_VERSION_FILE="$W/version" VAULT_TOKEN=fake \
      VAULT_UPGRADE_SNAPSHOT_DIR="$W/snaps" "${TEST_BASH:-bash}" "$SCRIPT" ${args[@]+"${args[@]}"} 2>&1)"; then got=pass; fi
  problem=""
  [ "$got" = "$want" ] || problem="got $got, want $want"
  if [ "$want" = pass ] && [ -z "${NOOP:-}" ]; then
    ls "$W"/snaps/*.snap >/dev/null 2>&1 || problem="$problem; no snapshot kept"
    case "$out" in *"Vault went from 2.0.1 to 2.2.2"*) : ;; *) problem="$problem; no success line" ;; esac
  fi
  if [ "$want" = stop ]; then case "$out" in *"Vault went from"*) problem="$problem; printed success on a stop" ;; esac; fi
  if [ -n "${PLAY_RAN:-}" ]; then
    ran=0; grep -q '^ansible-playbook' "$W/log" && ran=1
    [ "$ran" = "$PLAY_RAN" ] || problem="$problem; play ran=$ran, want $PLAY_RAN"
  fi
  if [ -n "${NAMES_SNAP:-}" ]; then case "$out" in *"snapshot taken before it"*) : ;; *) problem="$problem; the failure did not name the snapshot" ;; esac; fi
  if [ -n "$problem" ]; then fail=$((fail + 1)); echo "FAIL: $label: $problem"; echo "$out" | sed 's/^/    /'; else pass=$((pass + 1)); fi
}

run pass "happy path" --version 2.2.2 --
PLAY_RAN=0 run stop "no version" --
PLAY_RAN=0 run stop "bad version" --version "2.2;x" --
PLAY_RAN=0 run stop "inside the backup window" --version 2.2.2 -- FAKE_HM=0230
run pass "inside the window with --force" --version 2.2.2 --force -- FAKE_HM=0230
PLAY_RAN=0 run stop "sealed vault" --version 2.2.2 -- FAKE_SEALED=1
PLAY_RAN=0 run stop "shamir seal" --version 2.2.2 -- FAKE_SEAL_TYPE=shamir
NOOP=1 PLAY_RAN=0 run pass "already on the target" --version 2.0.1 --
PLAY_RAN=0 run stop "snapshot refused" --version 2.2.2 -- FAKE_SNAP_FAIL=1
PLAY_RAN=0 run stop "empty snapshot" --version 2.2.2 -- FAKE_SNAP_EMPTY=1
NAMES_SNAP=1 run stop "play fails" --version 2.2.2 -- FAKE_PLAY_FAIL=1
NAMES_SNAP=1 run stop "version did not change" --version 2.2.2 -- FAKE_NO_CHANGE=1
NAMES_SNAP=1 run stop "stuck sealed after the restart" --version 2.2.2 -- FAKE_STUCK_SEALED_AFTER=1
NAMES_SNAP=1 run stop "auth method lost" --version 2.2.2 -- FAKE_AUTH_LOST=1
NAMES_SNAP=1 run stop "a policy no longer parses" --version 2.2.2 -- FAKE_POLICY_BAD=1
NAMES_SNAP=1 run stop "root token dead after" --version 2.2.2 -- FAKE_TOKEN_DEAD_AFTER=1
NAMES_SNAP=1 run stop "public name down" --version 2.2.2 -- FAKE_C1=000
NAMES_SNAP=1 run stop "edge no longer denies init" --version 2.2.2 -- FAKE_C2=200

# The play connects with verification on, so every https host in it must be one the certificate names.
n=$((n + 1))
PLAY="$HERE/../ansible/playbooks/vault/upgrade-vault.yml"
CERT="$HERE/../environments/homelab/vault-ca.crt"
SANS="$(openssl x509 -in "$CERT" -noout -ext subjectAltName 2>/dev/null)"
bad=""
for h in $(grep -v '^ *#' "$PLAY" | grep -o 'https://[^:/" ]*' | sed 's#https://##' | sort -u); do
  case "$SANS" in *"$h"*) : ;; *) bad="$bad $h" ;; esac
done
hosts="$(grep -v '^ *#' "$PLAY" | grep -c 'https://')"
if [ -z "$SANS" ]; then fail=$((fail + 1)); echo "FAIL: the certificate's SANs were not read"
elif [ "$hosts" -lt 1 ]; then fail=$((fail + 1)); echo "FAIL: found no https host in the play, so the SAN check proved nothing"
elif [ -n "$bad" ]; then fail=$((fail + 1)); echo "FAIL: the play connects to a host the certificate does not name:$bad"
else pass=$((pass + 1)); fi

echo "test-upgrade-vault: $pass of $n cases passed"
[ "$fail" = 0 ] && [ "$n" -gt 0 ]
