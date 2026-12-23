#!/usr/bin/env bash
# Regression test for ansible/playbooks/files/runner-prune.sh and runner-prune-gate.sh (PET-1117).
# Fake `pgrep`, `docker`, `apt-get` and `df` on PATH. It proves: an idle workspace goes and a recently
# touched one stays even when its outer directory is old; the script never calls systemctl; a running
# job skips the run; an unproven hook skips the run; a job-started hook that waits on the lock cannot
# proceed while a prune holds it, and a prune that finds the lock held skips; a docker failure exits
# nonzero.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
script="$here/ansible/playbooks/files/runner-prune.sh"
gate="$here/ansible/playbooks/files/runner-prune-gate.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/bin" "$tmp/state"
printf '#!/bin/sh\necho "systemctl $*" >> "$LOG"\n' > "$tmp/bin/systemctl"
printf '#!/bin/sh\n[ "${JOB:-none}" = running ] && exit 0 || exit 1\n' > "$tmp/bin/pgrep"
cat > "$tmp/bin/docker" <<'S'
#!/bin/sh
echo "docker $*" >> "$LOG"
[ "${DOCKER_FAIL:-}" = 1 ] && exit 1
exit 0
S
printf '#!/bin/sh\nexit 0\n' > "$tmp/bin/apt-get"
printf '#!/bin/sh\nprintf "Avail\\n1000000\\n"\n' > "$tmp/bin/df"
chmod +x "$tmp"/bin/*
export LOG="$tmp/calls"

setup() {
  rm -rf "$tmp/work"; : > "$LOG"; rm -f "$tmp/state/hook-seen" "$tmp/state/lock"
  mkdir -p "$tmp/work/_temp" "$tmp/work/idle/idle" "$tmp/work/busy/busy"
  touch "$tmp/work/idle/idle/f" "$tmp/work/busy/busy/f"
  touch -d '30 days ago' "$tmp/work/idle/idle/f" "$tmp/work/idle/idle" "$tmp/work/idle"
  touch -d '30 days ago' "$tmp/work/busy"   # old outer directory, recent file inside
  : > "$tmp/env"; touch -d '1 hour ago' "$tmp/env"
}
run() { # extra env assignments
  env PATH="$tmp/bin:$PATH" RUNNER_WORK="$tmp/work" RUNNER_ENV="$tmp/env" STATE_DIR="$tmp/state" "$@" \
    bash "$script" > "$tmp/out" 2>&1 || echo "exit $?" >> "$tmp/out"
}
fail() { echo "FAIL: $1"; cat "$tmp/out"; cat "$LOG"; exit 1; }

setup; touch "$tmp/state/hook-seen"
run JOB=none
grep -q 'removed 1 idle and kept 1 recent' "$tmp/out" || fail "idle workspace not removed, or recent one not kept"
[ ! -d "$tmp/work/idle" ] && [ -d "$tmp/work/busy" ] || fail "wrong directories left"
grep -q systemctl "$LOG" && fail "the script touched systemctl"
echo ok idle-and-recent

setup; touch "$tmp/state/hook-seen"
run JOB=running
grep -q 'skipped, a job is running' "$tmp/out" && [ -d "$tmp/work/idle" ] || fail "running job not skipped"
echo ok running-job

setup
run JOB=none
grep -q 'no job has run through the job-started hook' "$tmp/out" && [ -d "$tmp/work/idle" ] || fail "unproven hook did not skip"
touch -d '2 hours ago' "$tmp/state/hook-seen"
run JOB=none
grep -q 'no job has run through' "$tmp/out" || fail "a stamp older than the env file counted as proof"
echo ok hook-proof

setup; touch "$tmp/state/hook-seen"
exec 8>"$tmp/state/lock"; flock 8
run JOB=none
grep -q 'another prune holds the lock' "$tmp/out" && [ -d "$tmp/work/idle" ] || fail "held lock did not skip"
# the hook waits while the lock is held: with a 1 second wait budget it must still be waiting
( STATE_DIR="$tmp/state" timeout 1 sh "$gate"; echo $? > "$tmp/gate.rc" ) || true
[ "$(cat "$tmp/gate.rc")" = 124 ] || fail "the hook did not wait for the held lock"
# a hook that waits out its budget with the lock still held must fail the job, not let it go
( STATE_DIR="$tmp/state" GATE_WAIT=1 sh "$gate" 2>"$tmp/gate.err"; echo $? > "$tmp/gate.rc" ) || true
[ "$(cat "$tmp/gate.rc")" = 1 ] && grep -q 'failing this job' "$tmp/gate.err" || fail "the hook let a job go after its wait ran out"
flock -u 8; exec 8>&-
STATE_DIR="$tmp/state" sh "$gate" || fail "the hook failed once the lock was free"
[ -e "$tmp/state/hook-seen" ] || fail "the hook did not record that it ran"
echo ok lock-and-hook

setup; touch "$tmp/state/hook-seen"
run JOB=none DOCKER_FAIL=1
grep -q '^exit 1' "$tmp/out" || fail "docker failure did not exit nonzero"
echo ok docker-failure
