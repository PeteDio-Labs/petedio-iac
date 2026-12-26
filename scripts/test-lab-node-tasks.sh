#!/usr/bin/env bash
# Tests for the node_tasks probe in scripts/lab-probe.sh, against a stub ssh on PATH.
# It checks that a token caller keeps its token id, that bad arguments are refused, that an
# empty answer says "0 task(s)", and that an ssh failure exits non-zero.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
PASS=0; FAIL=0
check(){ if [ "$2" = "$3" ]; then PASS=$((PASS+1)); else FAIL=$((FAIL+1)); printf 'FAIL %s: want [%s] got [%s]\n' "$1" "$3" "$2"; fi; }
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
cat > "$T/ssh" <<'SH'
#!/usr/bin/env bash
# The stub prints the file named by STUB_REPLY and records the remote command it was given.
printf '%s\n' "${!#}" > "$STUB_LOG"
[ "${STUB_FAIL:-0}" = 1 ] && exit 255
cat "$STUB_REPLY"
SH
chmod +x "$T/ssh"
export PATH="$T:$PATH" STUB_LOG="$T/cmd" STUB_REPLY="$T/reply"
run() { OUT="$(bash scripts/lab-probe.sh node_tasks "$1" 2>&1)"; RC=$?; }

cat > "$T/reply" <<'JSON'
[{"upid":"UPID:pve03:1:2:3:vzstart:249:petedio@pam!automation:","type":"vzstart","user":"petedio@pam","tokenid":"automation","starttime":1797333000,"status":"OK"},
 {"upid":"UPID:pve03:1:2:3:vzstop:249:root@pam:","type":"vzstop","user":"root@pam","starttime":1797330000,"status":"OK"}]
JSON
run "node=pve03 vmid=249 limit=5"
check "exits 0 on a task list" "$RC" 0
check "a token caller keeps its token id" "$(grep -c 'user=petedio@pam!automation ' <<<"$OUT")" 1
check "a caller with no token prints the user alone" "$(grep -c 'user=root@pam ' <<<"$OUT")" 1
check "the summary says how many tasks were read" "$(grep -c '^probe node_tasks: read 2 task(s) for guest 249 on pve03$' <<<"$OUT")" 1
check "the remote command is the fixed lab-read verb with the vmid and limit" "$(grep -cx 'lab-read node-tasks pve03 vmid 249 5' "$T/cmd")" 1

echo '[]' > "$T/reply"
run "node=pve03 vmid=249"
check "an empty list exits 0" "$RC" 0
check "an empty list says 0 task(s)" "$(grep -c 'read 0 task(s)' <<<"$OUT")" 1

run "node=pve03 vmid=249;id"; check "a vmid with a shell character is refused" "$RC" 2
run "node=pve04 vmid=249";    check "an unknown node is refused" "$RC" 2
run "node=pve03 vmid=249 limit=21"; check "a limit above 20 is refused" "$RC" 2
run "node=pve03 vmid=249 unit=x";   check "an unknown key is refused" "$RC" 2
run "node=pve03";             check "a missing vmid is refused" "$RC" 2

STUB_FAIL=1 run "node=pve03 vmid=249"
check "an ssh failure exits non-zero" "$((RC>0))" 1
check "an ssh failure says nothing was examined" "$(grep -c 'nothing was examined' <<<"$OUT")" 1

printf '%s passed, %s failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ] && [ "$PASS" -gt 0 ]
