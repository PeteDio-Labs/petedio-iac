#!/usr/bin/env bash
# test-lab-read.sh: run roles/lab-read's two scripts offline (PET-1258). Stub pvesh, sudo and logger
# record what would run. Each allowed verb must reach exactly one fixed pvesh call, and every request
# that tries a shell, a path, an extra word or a bad argument must be refused before pvesh runs.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
F="$ROOT/ansible/roles/lab-read/files"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
ran=0 failed=0
check() { ran=$((ran + 1)); if [ "$1" = 0 ]; then echo "ok   $2"; else echo "FAIL $2"; failed=$((failed + 1)); fi; }
mkdir -p "$T/bin" "$T/sbin"
# The scripts set PATH to the system directories, so a copy points them at the stubs instead.
sed "s#^export PATH=.*#export PATH=$T/bin#" "$F/lab-read" > "$T/sbin/lab-read"
sed -e "s#^export PATH=.*#export PATH=$T/bin#" -e "s#/usr/local/sbin/lab-read#$T/sbin/lab-read#" "$F/lab-read-ssh" > "$T/sbin/lab-read-ssh"
chmod +x "$T/sbin/"*
printf '#!/bin/bash\nprintf "pvesh %%s\\n" "$*" >> "%s/calls"\n' "$T" > "$T/bin/pvesh"
printf '#!/bin/bash\n[ "$1" = -n ] && shift; exec "$@"\n' > "$T/bin/sudo"
printf '#!/bin/bash\nexit 0\n' > "$T/bin/logger"
cp /bin/bash "$T/bin/bash"; for b in cat env; do ln -sf "$(command -v $b)" "$T/bin/$b"; done
chmod +x "$T/bin/"*
req() { : > "$T/calls"; SSH_ORIGINAL_COMMAND="$1" "$T/sbin/lab-read-ssh" > "$T/out" 2>&1; }
allowed() { req "$1"; rc=$?; [ $rc -eq 0 ] && [ "$(cat "$T/calls")" = "pvesh $2" ]; check $? "allows '$1'"; }
refused() { req "$1"; rc=$?; [ $rc -eq 2 ] && [ ! -s "$T/calls" ]; check $? "refuses '$1' with exit 2"; }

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

echo "lab-read tests: ran $ran checks, $failed failed"
[ "$ran" -gt 0 ] && [ "$failed" -eq 0 ]
