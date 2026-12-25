#!/usr/bin/env bash
# test-rotate-lxc-ssh — run the address and exit-code logic of rotate-lxc-ssh.sh on recorded
# answers (PET-729). The lab produced these shapes on 2026-10-21: a container with no
# authorized_keys (102, 112, 221), an address on net1 (seerr 101) and a DHCP container (102).
#
#   ./scripts/test-rotate-lxc-ssh.sh
#
# Contacts nothing. It sources the shipped script with ROTATE_LXC_SSH_SOURCE_ONLY=1, so the
# functions under test are the real ones, and it replaces on_node with a local runner.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PASS=0; FAIL=0; SKIPPED=0
ok()   { PASS=$((PASS + 1)); printf '  ok   %s\n' "$1"; }
skip() { SKIPPED=$((SKIPPED + 1)); printf '  SKIP %s\n' "$1"; }
bad()  { FAIL=$((FAIL + 1)); printf '  FAIL %s\n       want %s, got %s\n' "$1" "$2" "$3"; }
eq()   { [ "$3" = "$2" ] && ok "$1" || bad "$1" "[$2]" "[$3]"; }

export ROTATE_LXC_SSH_SOURCE_ONLY=1
# shellcheck source=/dev/null
. "$HERE/rotate-lxc-ssh.sh"
set +e
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT

echo "NODES covers every Proxmox node in ansible/inventory (PET-1349)"
# A node is an inventory host whose name starts with "pve", in any group, block or inline style.
# A group such as pve_gpu also starts with "pve"; it has no address until a host key follows it.
node_addresses() {
  awk 'FNR == 1 { d = -1 }
       /^ *(#|$)/ { next }
       { match($0, /^ */); n = RLENGTH }
       d >= 0 && n <= d { d = -1 }
       /^ *pve[A-Za-z0-9_-]*:/ { d = n }
       d >= 0 && match($0, /ansible_host: *[0-9.]+/) { v = substr($0, RSTART, RLENGTH); sub(/.*: */, "", v); print v }' "$@" | sort -u
}
WANT="$(node_addresses "$HERE"/../ansible/inventory/*.yml | paste -sd' ' -)"
GOT="$(printf '%s\n' "${NODES[@]#root@}" | sort -u | paste -sd' ' -)"
# Fewer than three means the reader broke, which must not pass as a match.
if [ "$(wc -w <<<"$WANT")" -ge 3 ]; then ok "inventory names $(wc -w <<<"$WANT" | tr -d ' ') nodes"
else bad "inventory names at least 3 nodes" "3 or more" "[$WANT]"; fi
eq "NODES is exactly the inventory's nodes" "$WANT" "$GOT"

echo "config_ip"
eq "net0 static" 192.168.50.112 "$(config_ip <<<$'arch: amd64\nnet0: name=eth0,bridge=vmbr0,gw=192.168.50.1,hwaddr=AA:BB,ip=192.168.50.112/24,type=veth')"
eq "net1 static (seerr)" 192.168.50.101 "$(config_ip <<<$'net0: name=eth0,bridge=vmbr0,hwaddr=AA:BB,type=veth\nnet1: name=eth1,bridge=vmbr0,ip=192.168.50.101/24,type=veth')"
eq "dhcp" "" "$(config_ip <<<'net0: name=eth0,bridge=vmbr0,ip=dhcp,type=veth')"
eq "no net line" "" "$(config_ip <<<'arch: amd64')"
eq "first static wins" 10.0.0.5 "$(config_ip <<<$'net0: name=eth0,ip=dhcp\nnet1: name=eth1,ip=10.0.0.5/24\nnet2: name=eth2,ip=10.0.0.6/24')"

echo "pick_ip"
eq "takes the LAN address" 192.168.50.7 "$(pick_ip <<<$'192.168.86.4\n192.168.50.7')"
eq "no non-LAN fallback" "" "$(pick_ip <<<$'192.168.86.4\n10.1.1.1')"
eq "ignores noise" "" "$(pick_ip <<<$'fe80::1\n\n')"
eq "empty" "" "$(pick_ip </dev/null)"

echo "login (ssh stubbed with recorded stderr)"
ssh() { printf '%s\n' "$STUB_ERR" >&2; return "$STUB_RC"; }
STUB_RC=255 STUB_ERR='root@x: Permission denied (publickey).' ; eq "denied" denied "$(login 10.0.0.1 /dev/null)"
STUB_RC=255 STUB_ERR='ssh: connect to host 10.0.0.1 port 22: Connection refused' ; eq "closed port 22 (112)" refused "$(login 10.0.0.1 /dev/null)"
STUB_RC=255 STUB_ERR='ssh: connect to host 10.0.0.1 port 22: Connection timed out' ; eq "timeout stays a fault" unreachable "$(login 10.0.0.1 /dev/null)"
STUB_RC=0 STUB_ERR='' ; eq "key accepted" ok "$(login 10.0.0.1 /dev/null)"
eq "no address" unreachable "$(login "" /dev/null)"
unset -f ssh

echo "has_key exit codes (pct stubbed to run the command locally)"
export AUTH="$T/authorized_keys"
MAT=AAAAC3NzaC1lZDI1NTE5AAAAIExampleExampleExampleExample1234567
FAKE_RC=0
on_node() { shift; eval "$*"; }
# A failed pct exec or ssh prints nothing and exits non-zero, 1 included.
pct() { [ "$FAKE_RC" -eq 0 ] || return "$FAKE_RC"; shift 3; "$@"; }
rm -f "$AUTH"
has_key 102 n "$MAT"; eq "file absent -> absent (1)" 1 $?
printf 'ssh-ed25519 OTHER x\n' > "$AUTH"
has_key 1 n "$MAT"; eq "key not in file -> absent (1)" 1 $?
printf 'ssh-ed25519 %s c\n' "$MAT" >> "$AUTH"
has_key 1 n "$MAT"; eq "key in file -> present (0)" 0 $?
FAKE_RC=1;   has_key 1 n "$MAT"; eq "failed pct exec exiting 1 is a fault, not absent (2)" 2 $?
FAKE_RC=255; has_key 1 n "$MAT"; eq "failed pct exec / ssh exiting 255 is a fault (2)" 2 $?
FAKE_RC=0
mkdir "$T/bin"; printf '#!/bin/sh\nexit 2\n' > "$T/bin/grep"; chmod +x "$T/bin/grep"
PATH="$T/bin:$PATH" has_key 1 n "$MAT"; eq "grep read error is a fault (2)" 2 $?
chmod 000 "$AUTH"; has_key 1 n "$MAT"; rc=$?; chmod 600 "$AUTH"
if [ "$(id -u)" -eq 0 ]; then skip "unreadable file: root reads it, so this case did not run (the fake-grep case above covers the fault path)"
else eq "unreadable file is a fault (2)" 2 "$rc"; fi

echo "remove_key (same stub; a grep read error must not rewrite the file)"
export TMP="$T"
printf 'ssh-ed25519 KEEP1 a\nssh-ed25519 %s old\nssh-ed25519 KEEP2 b\n' "$MAT" > "$AUTH"
remove_key 1 n "$MAT"; eq "removes the old line" 0 $?
eq "keeps the other two" "ssh-ed25519 KEEP1 a|ssh-ed25519 KEEP2 b" "$(paste -sd'|' "$AUTH")"
printf 'ssh-ed25519 KEEP1 a\nssh-ed25519 %s old\n' "$MAT" > "$AUTH"; before="$(cat "$AUTH")"
PATH="$T/bin:$PATH" remove_key 1 n "$MAT"; eq "grep read error is refused (1)" 1 $?
eq "file untouched after the grep error" "$before" "$(cat "$AUTH")"
eq "reason recorded" GREP_ERROR "$(cat "$T/remove_key_reason")"
printf 'ssh-ed25519 %s old\n' "$MAT" > "$AUTH"; before="$(cat "$AUTH")"
remove_key 1 n "$MAT"; eq "would-empty file is refused (1)" 1 $?
eq "file untouched when it would empty" "$before" "$(cat "$AUTH")"
FAKE_RC=1; remove_key 1 n "$MAT"; eq "failed pct exec is refused (1)" 1 $?; FAKE_RC=0

echo "node file (same stub, pointed at a temp file)"
printf 'ssh-ed25519 KEEP1 a' > "$AUTH"; export NODE_AUTH="$AUTH"
node_has_key n "$MAT"; eq "node without the key (1)" 1 $?
printf 'ssh-ed25519 %s new\n' "$MAT" | node_append n; eq "append" 0 $?
eq "append adds its own newline" "ssh-ed25519 KEEP1 a|ssh-ed25519 $MAT new" "$(paste -sd'|' "$AUTH")"
node_has_key n "$MAT"; eq "node with the key (0)" 0 $?
node_remove_key n "$MAT"; eq "remove" 0 $?
eq "other lines stay" "ssh-ed25519 KEEP1 a" "$(cat "$AUTH")"
printf 'ssh-ed25519 %s old\n' "$MAT" > "$AUTH"
node_remove_key n "$MAT"; eq "would-empty node file is refused (1)" 1 $?
FAKE_RC=0; on_node() { return 255; }; node_has_key n "$MAT"; eq "unreachable node is a fault (2)" 2 $?
on_node() { shift; eval "$*"; }

echo "live_ip (on_node stubbed with recorded output)"
on_node() { case "$2" in *hostname*) printf '%s\n' "$HOSTNAME_I" ;; *"ip -4"*) printf '%s\n' "$IPA" ;; esac; }
HOSTNAME_I="192.168.50.102 "; IPA=""
eq "hostname -I" 192.168.50.102 "$(live_ip 102 n)"
HOSTNAME_I="192.168.86.9 172.17.0.2"; IPA=""
eq "no LAN address -> nothing (a fault upstream)" "" "$(live_ip 102 n)"
HOSTNAME_I="192.168.86.9"; IPA='2: eth0    inet 192.168.50.104/24 brd 192.168.50.255 scope global eth0'
eq "mesh from hostname -I, LAN from ip addr" 192.168.50.104 "$(live_ip 102 n)"
HOSTNAME_I=""; IPA='2: eth0    inet 192.168.50.103/24 brd 192.168.50.255 scope global eth0'
eq "ip addr fallback ignores brd" 192.168.50.103 "$(live_ip 102 n)"
HOSTNAME_I=""; IPA=""
eq "nothing comes back" "" "$(live_ip 102 n)"

echo "ctip (a DHCP address is read again at each use)"
HOSTNAME_I="192.168.50.110"; IPA=""
eq "static passes through" 192.168.50.5 "$(ctip n 102 192.168.50.5)"
eq "dhcp, first read" 192.168.50.110 "$(ctip n 102 none)"
HOSTNAME_I="192.168.50.111"
eq "dhcp, lease changed" 192.168.50.111 "$(ctip n 102 none)"

echo "a whole run against a fake lab (ssh and vault stubbed; nothing leaves this machine)"
unset -f on_node pct
if command -v jq >/dev/null && command -v ssh-keygen >/dev/null; then
  umask 077  # the fake lab holds throwaway keys
  F="$T/fake"; mkdir -p "$F/bin" "$F/home/.ssh"
  cat > "$F/bin/ssh" <<'STUB'
#!/usr/bin/env bash
# Fake ssh: "true" is a login with -i KEY; anything else is a command on a node.
key=""; while [ $# -gt 0 ]; do case "$1" in -o|-F) shift 2 ;; -i) key="$2"; shift 2 ;; -n) shift ;; *) break ;; esac; done
ip="${1#root@}"; shift; cmd="$*"
dir_of() { case "$1" in 192.168.50.1[012]) echo "$F/nodes" ;; *) echo "$F/ct/${1##*.}" ;; esac; }
if [ "$cmd" = true ]; then
  mat="$(ssh-keygen -y -f "$key" | awk '{print $2}')"
  grep -qsF "$mat" "$(dir_of "$ip")/authorized_keys" && exit 0
  echo 'Permission denied (publickey).' >&2; exit 255
fi
n="${ip##*.}"
case "$cmd" in
  "pct list") printf 'VMID Status\n'; for c in $(cat "$F/on$n"); do echo "$c running"; done ;;
  "pct config "*) echo "net0: name=eth0,ip=192.168.50.${cmd##* }/24" ;;
  "pct exec "*) rest="${cmd#pct exec }"; id="${rest%% *}"; rest="${rest#* -- }"
    eval "${rest//\/root\/.ssh\/authorized_keys/$F/ct/$id/authorized_keys}" ;;
  *) c="${cmd//\/root\/.ssh\/authorized_keys/$F/nodes/authorized_keys}"
     eval "${c//\/etc\/pve\/priv\/authorized_keys/$F/nodes/authorized_keys}" ;;
esac
STUB
  cat > "$F/bin/vault" <<'STUB'
#!/usr/bin/env bash
case "$1 $2" in
  "token lookup") exit 0 ;;
  "kv get") case "$3" in -format=json) jq '{data:{data:.}}' "$F/kv.json" ;; -field=public_key) jq -r .public_key "$F/kv.json" ;; esac ;;
  "kv put") cp "${4#@}" "$F/kv.json" ;;
  *) exit 9 ;;
esac
STUB
  chmod +x "$F/bin/ssh" "$F/bin/vault"
  # fake_lab <nodes trust the key: 1 or 0>
  fake_lab() {
    rm -rf "$F/ct" "$F/nodes" "$F"/old "$F"/old.pub; mkdir -p "$F/nodes"
    ssh-keygen -q -t ed25519 -N '' -C old -f "$F/old"
    jq -n --rawfile pub "$F/old.pub" --rawfile priv "$F/old" '{public_key:($pub|rtrimstr("\n")),private_key:$priv}' > "$F/kv.json"
    echo 246 > "$F/on12"; echo 110 > "$F/on11"; echo "223 231 245" > "$F/on10"
    for c in 246 110 223 231 245; do mkdir -p "$F/ct/$c"; { echo "ssh-ed25519 KEEPCT c"; cat "$F/old.pub"; } > "$F/ct/$c/authorized_keys"; done
    echo "ssh-ed25519 KEEPNODE n" > "$F/nodes/authorized_keys"
    [ "$1" -eq 0 ] || cat "$F/old.pub" >> "$F/nodes/authorized_keys"
    OLD="$(awk '{print $2}' "$F/old.pub")"
  }
  run() { env -u ROTATE_LXC_SSH_SOURCE_ONLY F="$F" HOME="$F/home" PATH="$F/bin:$PATH" TMPDIR="$T" VAULT_TOKEN=fake \
    PVE_SSH_KEY="$F/home/.ssh/node" "$BASH" "$HERE/rotate-lxc-ssh.sh" "$@" > "$F/out" 2>&1; }
  ssh-keygen -q -t ed25519 -N '' -C node -f "$F/home/.ssh/node"
  new_mat() { jq -r .public_key "$F/kv.json" | awk '{print $2}'; }
  count() { cat "$@" | grep -cF "$OLD"; }

  fake_lab 1; before="$(cat "$F/nodes/authorized_keys")"; run --check; eq "--check exits 0" 0 $?
  eq "--check reports the nodes" 1 "$(grep -c '5 containers and 3 nodes trust the key' "$F/out")"
  eq "--check changes nothing" "$before" "$(cat "$F/nodes/authorized_keys")"
  run; rc=$?; eq "rotation exits 0" 0 "$rc"; [ "$rc" -eq 0 ] || tail -5 "$F/out"
  eq "old key gone from the nodes and every container" 0 "$(count "$F/nodes/authorized_keys" "$F"/ct/*/authorized_keys)"
  eq "new key on the nodes" 1 "$(grep -cF "$(new_mat)" "$F/nodes/authorized_keys")"
  eq "other node lines stay" 1 "$(grep -c KEEPNODE "$F/nodes/authorized_keys")"

  fake_lab 0; run; eq "rotation with untrusting nodes exits 0" 0 $?
  eq "node file left alone" "ssh-ed25519 KEEPNODE n" "$(cat "$F/nodes/authorized_keys")"

  fake_lab 1; cp "$F/old" "$F/home/.ssh/node"; run; eq "logging in with the rotated key is refused" 1 $?
  eq "and says why" 1 "$(grep -c 'is the key being rotated' "$F/out")"
  eq "node file unchanged" 1 "$(count "$F/nodes/authorized_keys")"
  ssh-keygen -q -t ed25519 -N '' -C node -f "$F/home/.ssh/node" <<<y >/dev/null

  fake_lab 1; ssh-keygen -q -t ed25519 -N '' -f "$F/other"
  jq --rawfile priv "$F/other" '.private_key=$priv' "$F/kv.json" > "$F/kv2" && mv "$F/kv2" "$F/kv.json"
  run; eq "a private key that does not match is refused" 1 $?
  eq "and says why" 1 "$(grep -c 'does not match' "$F/out")"
  rm -f "$F/other" "$F/other.pub"

  # A run that died after the Vault write: Vault holds the new pair and the previous public key.
  fake_lab 1; ssh-keygen -q -t ed25519 -N '' -C new -f "$F/other"
  for f in "$F/nodes/authorized_keys" "$F"/ct/*/authorized_keys; do [ -e "$f" ] || continue; cat "$F/other.pub" >> "$f"; done
  jq -n --rawfile pub "$F/other.pub" --rawfile priv "$F/other" --rawfile prev "$F/old.pub" \
    '{public_key:($pub|rtrimstr("\n")),private_key:$priv,previous_public_key:($prev|rtrimstr("\n"))}' > "$F/kv.json"
  run; eq "a resume exits 0" 0 $?
  eq "the resume removes the old key everywhere" 0 "$(count "$F/nodes/authorized_keys" "$F"/ct/*/authorized_keys)"
  eq "and clears previous_public_key" false "$(jq 'has("previous_public_key")' "$F/kv.json")"
  rm -f "$F/other" "$F/other.pub"
else
  skip "no jq or ssh-keygen: the whole-run cases did not run"
fi

echo
echo "$PASS passed, $FAIL failed, $SKIPPED skipped."
[ "$FAIL" -eq 0 ] && [ "$PASS" -ge 63 ] || exit 1
