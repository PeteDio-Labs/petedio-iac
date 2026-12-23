#!/usr/bin/env bash
# test-lab-read.sh: run roles/lab-read's scripts offline (PET-1258, PET-1260). Stub pvesh, pct,
# python3, sudo, id and logger record what would run. Each allowed verb must reach exactly one fixed
# call, and every request that tries a shell, a path, an extra word or a bad argument must be
# refused before anything runs. The forced command picks its tool from the account name, so each
# account reaches only its own tool.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
F="$ROOT/ansible/roles/lab-read/files"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
ran=0 failed=0
check() { ran=$((ran + 1)); if [ "$1" = 0 ]; then echo "ok   $2"; else echo "FAIL $2"; failed=$((failed + 1)); fi; }
mkdir -p "$T/bin" "$T/sbin"
# The scripts set PATH to the system directories, so a copy points them at the stubs instead.
sed "s#^export PATH=.*#export PATH=$T/bin#" "$F/lab-read" > "$T/sbin/lab-read"
sed -e "s#^export PATH=.*#export PATH=$T/bin#" -e "s#^LIB=.*#LIB=$T/lib#" "$F/lab-patch" > "$T/sbin/lab-patch"
sed -e "s#^export PATH=.*#export PATH=$T/bin#" -e "s#/usr/local/sbin/\$TOOL#$T/sbin/\$TOOL#" "$F/lab-read-ssh" > "$T/sbin/lab-read-ssh"
mkdir -p "$T/lib"; echo 'echo PATCH-SCRIPT' > "$T/lib/security-patch.sh"; : > "$T/lib/backup-gate.py"
chmod +x "$T/sbin/"*
printf '#!/bin/bash\nprintf "pvesh %%s\\n" "$*" >> "%s/calls"\n' "$T" > "$T/bin/pvesh"
printf '#!/bin/bash\n[ "$1" = -n ] && shift; exec "$@"\n' > "$T/bin/sudo"
printf '#!/bin/bash\nexit 0\n' > "$T/bin/logger"
printf '#!/bin/bash\necho "$TEST_USER"\n' > "$T/bin/id"
printf '#!/bin/bash\necho pve02\n' > "$T/bin/hostname"
# pct status reports running only for 222; any other pct call is recorded with its stdin's first line.
printf '#!/bin/bash\nif [ "$1" = status ]; then [ "$2" = 222 ] && echo "status: running" || echo "status: stopped"; exit 0; fi\nprintf "pct %%s <%%s\\n" "$*" "$([ "$1" = exec ] && head -1)" >> "%s/calls"\n' "$T" > "$T/bin/pct"
printf '#!/bin/bash\nshift; printf "gate %%s\\n" "$*" >> "%s/calls"\n' "$T" > "$T/bin/python3"
cp /bin/bash "$T/bin/bash"; for b in cat env grep head; do ln -sf "$(command -v $b)" "$T/bin/$b"; done
chmod +x "$T/bin/"*
export TEST_USER=lab-read
req() { : > "$T/calls"; SSH_ORIGINAL_COMMAND="$1" "$T/sbin/lab-read-ssh" > "$T/out" 2>&1 < /dev/null; }
allowed() { req "$1"; rc=$?; [ $rc -eq 0 ] && [ "$(cat "$T/calls")" = "pvesh $2" ]; check $? "allows '$1'"; }
refused() { req "$1"; rc=$?; [ $rc -eq 2 ] && [ ! -s "$T/calls" ]; check $? "$TEST_USER refuses '$1' with exit 2"; }
ran_as() { req "$1"; rc=$?; [ $rc -eq 0 ] && [ "$(cat "$T/calls")" = "$2" ]; check $? "$TEST_USER allows '$1'"; }

allowed "lab-read cluster-resources" "get /cluster/resources --type vm --output-format json"
allowed "cluster-backup" "get /cluster/backup --output-format json"
allowed "lab-read node-tasks pve01 vzdump 3" "get /nodes/pve01/tasks --typefilter vzdump --limit 3 --output-format json"
allowed "lab-read node-tasks pve03 vmid 222 20" "get /nodes/pve03/tasks --vmid 222 --limit 20 --output-format json"
allowed "lab-read task-log pve02 UPID:pve02:0001A2B3:00C0FFEE:6769A1B2:vzdump::root@pam:" "get /nodes/pve02/tasks/UPID:pve02:0001A2B3:00C0FFEE:6769A1B2:vzdump::root@pam:/log --limit 5000 --output-format json"

refused ""
refused "   "
refused "lab-read"
refused "pct exec 223 -- id"
refused "lab-read cluster-resources; id"
refused 'lab-read cluster-resources $(id)'
refused "lab-read cluster-resources | sh"
refused "lab-read cluster-resources extra"
refused "lab-read node-tasks pve04 vzdump 3"
refused "lab-read node-tasks pve01 vzdump 4"
refused "lab-read node-tasks pve01 vmid 22 5"
refused "lab-read node-tasks pve01 vmid 222 21"
refused "lab-read task-log pve01 UPID:../../access"
refused "lab-read task-log pve01 /etc/shadow"
refused "lab-read shell"
refused "lab-read lab-read cluster-resources"
refused "$(printf 'lab-read cluster-resources\nid')"
refused "lab-read node-tasks pve01 vzdump"
refused "lab-patch guests"

TEST_USER=lab-patch
ran_as "lab-patch guests" "pct list <"
ran_as "gate 30 222,223 - -" "gate pve02 30 222,223   "
ran_as "lab-patch gate 30 222,223 223 222:48,223:12" "gate pve02 30 222,223 223  222:48,223:12"
ran_as "lab-patch patch plan 222" "pct exec 222 -- sh -s plan <echo PATCH-SCRIPT"
ran_as "lab-patch patch apply 222" "pct exec 222 -- sh -s apply <echo PATCH-SCRIPT"
refused "lab-patch patch apply 223"
refused "lab-patch patch upgrade 222"
refused "lab-patch patch apply 22"
refused "lab-patch patch apply 222 extra"
refused "lab-patch gate 30 222;id - -"
refused "lab-patch gate 30 ../x - -"
refused "lab-patch gate 99999 222 - -"
refused "lab-patch gate 30 222 - 222"
refused "lab-patch guests extra"
refused "lab-patch cluster-resources"
refused "lab-read cluster-resources"
refused "pct exec 222 -- id"

TEST_USER=lab-runner
refused "lab-read cluster-resources"
refused "lab-patch guests"

echo "lab-read tests: ran $ran checks, $failed failed"
[ "$ran" -gt 0 ] && [ "$failed" -eq 0 ]
