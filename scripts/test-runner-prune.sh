#!/usr/bin/env bash
# Regression test for ansible/playbooks/files/runner-prune.sh (PET-1117). Fake `systemctl`, `pgrep`,
# `docker`, `apt-get` and `df` on PATH. It proves: the listener stops before any deletion; a job that
# starts after the first check but before the stop deletes nothing and restarts the listener; a
# running job skips the run; an idle workspace goes and a recently touched one stays, even when its
# outer directory is old; no runner unit is a failure, not a pass.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
script="$here/ansible/playbooks/files/runner-prune.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/bin" "$tmp/log"
cat > "$tmp/bin/systemctl" <<'S'
#!/bin/sh
echo "systemctl $*" >> "$LOG/calls"
case "$1" in list-units) [ "${NO_UNITS:-}" = 1 ] || echo "actions.runner.x.runner-233.service loaded active running x" ;; esac
S
cat > "$tmp/bin/pgrep" <<'S'
#!/bin/sh
n=$(cat "$LOG/pgrep.n" 2>/dev/null || echo 0); n=$((n + 1)); echo $n > "$LOG/pgrep.n"
case "${JOB:-none}" in
  running) exit 0 ;;
  late) [ "$n" -ge 2 ] && exit 0 || exit 1 ;;
  *) exit 1 ;;
esac
S
printf '#!/bin/sh\necho "docker $*" >> "$LOG/calls"\n' > "$tmp/bin/docker"
printf '#!/bin/sh\nexit 0\n' > "$tmp/bin/apt-get"
printf '#!/bin/sh\nprintf "Avail\\n1000000\\n"\n' > "$tmp/bin/df"
chmod +x "$tmp"/bin/*

run() { # name job extra-env
  rm -f "$tmp/log/calls" "$tmp/log/pgrep.n"; : > "$tmp/log/calls"
  mkdir -p "$tmp/work/_temp" "$tmp/work/idle/idle" "$tmp/work/busy/busy"
  touch "$tmp/work/idle/idle/f" "$tmp/work/busy/busy/f"
  touch -d '30 days ago' "$tmp/work/idle/idle/f" "$tmp/work/idle/idle" "$tmp/work/idle"
  touch -d '30 days ago' "$tmp/work/busy"   # old outer directory, recent file inside
  env PATH="$tmp/bin:$PATH" LOG="$tmp/log" RUNNER_WORK="$tmp/work" JOB="$2" ${3:-} bash "$script" > "$tmp/out" 2>&1 || echo "exit $?" >> "$tmp/out"
}
fail() { echo "FAIL: $1"; cat "$tmp/out"; cat "$tmp/log/calls"; exit 1; }

run idle none
grep -q 'removed 1 idle and kept 1 recent' "$tmp/out" || fail "idle workspace not removed, or recent one not kept"
[ ! -d "$tmp/work/idle" ] && [ -d "$tmp/work/busy" ] || fail "wrong directories left"
[ "$(grep -n 'systemctl stop' "$tmp/log/calls" | cut -d: -f1)" -lt "$(grep -n 'docker image prune' "$tmp/log/calls" | cut -d: -f1)" ] || fail "listener did not stop before the prune"
tail -1 "$tmp/log/calls" | grep -q 'systemctl start' || fail "listener not started again"
echo ok idle-and-recent

run job running
grep -q 'skipped, a job is running' "$tmp/out" || fail "running job not skipped"
grep -q 'systemctl stop' "$tmp/log/calls" && fail "stopped the listener under a running job"
echo ok running-job

run job late
grep -q 'a job started before the listener stopped' "$tmp/out" || fail "late job not caught"
[ -d "$tmp/work/idle" ] || fail "deleted under a late job"
tail -1 "$tmp/log/calls" | grep -q 'systemctl start' || fail "listener not restarted after a late job"
echo ok late-job

run none none NO_UNITS=1
grep -q 'FAILED, no actions.runner' "$tmp/out" && grep -q '^exit 1' "$tmp/out" || fail "no unit did not fail"
echo ok no-unit
