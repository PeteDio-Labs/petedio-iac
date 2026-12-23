#!/usr/bin/env bash
# test-lab-patch-window.sh: run scripts/lab-patch-window.sh offline against fake nodes (PET-1260). A
# stub ssh answers each lab-patch verb from a per-node fixture. Each case checks the driver's exit,
# its summary line, and what scripts/lab-window.py verify says about its log.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
ran=0 failed=0 rc=0
export rc  # read inside expect's eval
check() { ran=$((ran + 1)); if [ "$1" = 0 ]; then echo "ok   $2"; else echo "FAIL $2"; failed=$((failed + 1)); fi; }
# expect <condition> <description>: the condition is a test written as a string, run here.
expect() { local r=0; eval "$1" || r=1; check "$r" "$2"; }
mkdir -p "$T/bin"
# The stub reads $T/fx/<address>/<verb>: guests is the pct list text, gate is "rc|line", and
# patch-<vmid> is "rc|last line". A missing address directory means the node is unreachable.
cat > "$T/bin/ssh" <<STUB
#!/bin/bash
while [ "\${1#-}" != "\$1" ]; do case "\$1" in -o) shift 2 ;; *) shift ;; esac; done
addr="\$1"; shift; [ "\$1" = lab-patch ] && shift
d="$T/fx/\$addr"; [ -d "\$d" ] || { echo "ssh: connect to host \$addr: No route to host" >&2; exit 255; }
echo "\$addr \$*" >> "$T/calls"
case "\$1" in
  guests) cat "\$d/guests" ;;
  gate) IFS='|' read -r rc line < "\$d/gate"; echo "\$line"; exit "\$rc" ;;
  patch) [ "\$2" = apply ] || exit 9; IFS='|' read -r rc line < "\$d/patch-\$3"; echo "apt noise"; echo "\$line"; exit "\$rc" ;;
esac
STUB
chmod +x "$T/bin/ssh"
export PATH="$T/bin:$PATH"
OK='RESULT|apply|debian|security=2|held=0|patched=2|remaining=0|reboot=no|lists=0'

fixture() {
  rm -rf "$T/fx"; : > "$T/calls"
  for a in 192.168.50.12 192.168.50.11 192.168.50.10; do mkdir -p "$T/fx/$a"; printf 'VMID       Status     Lock         Name\n' > "$T/fx/$a/guests"; echo "0|GATE|ok|fine" > "$T/fx/$a/gate"; done
  printf '101        running                 seerr\n104        running                 sonarr\n105        stopped                 radarr\n' >> "$T/fx/192.168.50.10/guests"
  for v in 101 104 105; do echo "0|$OK" > "$T/fx/192.168.50.10/patch-$v"; done
}
run() { LAB_PATCH_ONLY="$1" LAB_PATCH_KNOWN="$2" bash "$ROOT/scripts/lab-patch-window.sh" "$3" > "$T/log" 2>&1; echo $?; }
summary() { grep -E '^patch window ' "$T/log" | tail -1; }

fixture
rc=$(run 101,104,105 101,104,105 apps)
expect '[ "$rc" = 0 ] && [ "$(summary)" = "patch window apps: 3 of 3 nodes, changed=2, skipped=0, failed=0, unreachable=0 (exit 0)" ]' "a clean batch exits 0 and counts 3 nodes and 2 patched guests"
grep -q "Rows by vmid: {101: 'apply|debian|security=2|held=0|patched=2|remaining=0|reboot=no|lists=0', 104: " "$T/log"; check $? "the rows line keeps the playbook's shape"
grep -q 'pve03: Chosen: \[101, 104\]. Not running on this node: \[105\]' "$T/log"; check $? "a stopped batch guest is listed as not running, never patched"
grep -q '192.168.50.10 gate 30 101,104 223,249 244:192,247:192' "$T/calls"; check $? "the gate gets the playbook's age, exemptions and overrides"
! grep -q 'patch apply 105' "$T/calls"; check $? "a stopped guest gets no patch call"
expect '[ "$(grep -c "GATE|skipped|" "$T/log")" = 2 ]' "a node with no chosen guest says its gate was skipped"

fixture; printf '999        running                 stray\n' >> "$T/fx/192.168.50.12/guests"
rc=$(run 101,104,105 101,104,105 apps)
expect '[ "$rc" = 2 ] && grep -q '\''running guests \[999\] are on no line'\'' "$T/log" && ! grep -q '\''patch apply'\'' "$T/calls"' "a running guest on no batch line stops the run before any patch"

fixture; echo "1|GATE|stale|104 has no backup under 30h" > "$T/fx/192.168.50.10/gate"
rc=$(run 101,104,105 101,104,105 apps)
expect '[ "$rc" = 2 ] && grep -q '\''GATE|stale|'\'' "$T/log" && ! grep -q '\''patch apply'\'' "$T/calls"' "a stale gate stops the node with no patch call"

fixture; echo "1|ERR apt-get install failed" > "$T/fx/192.168.50.10/patch-104"
rc=$(run 101,104,105 101,104,105 apps)
expect '[ "$rc" = 2 ] && grep -q '\''failed=1'\'' <<<"$(summary)"' "a guest with no RESULT line fails the run"

fixture; echo "0|${OK/remaining=0/remaining=3}" > "$T/fx/192.168.50.10/patch-104"
rc=$(run 101,104,105 101,104,105 apps)
expect '[ "$rc" = 2 ]' "a guest with updates left fails the run"

fixture; rm -rf "$T/fx/192.168.50.11"
rc=$(run 101,104,105 101,104,105 apps)
expect '[ "$rc" = 2 ] && grep -q '\''1 of 3 nodes.*unreachable=1'\'' <<<"$(summary)"' "an unreachable node stops the run and is counted"

rc=$(run '101;id' 101 apps); expect '[ "$rc" = 2 ]' "an id list with a shell character is refused"
rc=$(run 101 101 'apps x'); expect '[ "$rc" = 2 ]' "a batch name with a space is refused"

echo "lab-patch-window tests: ran $ran checks, $failed failed"
[ "$ran" -gt 0 ] && [ "$failed" -eq 0 ]
