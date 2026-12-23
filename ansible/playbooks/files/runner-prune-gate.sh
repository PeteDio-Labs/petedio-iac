#!/bin/sh
# runner-prune-gate: the runner's job-started hook (PET-1117). Installed by
# ansible/playbooks/services/prune-runners.yml and named by ACTIONS_RUNNER_HOOK_JOB_STARTED in the
# runner's .env.
#
# runner-prune holds STATE_DIR/lock for the whole of its deletion. This hook takes the same lock for
# an instant before each job's steps run, so a job that starts during a prune waits for it to end
# and never loses a workspace to it. It then records that the hook ran, which is how runner-prune
# knows the hook is active. It waits 30 minutes at most. If the lock is still held then, the hook
# FAILS the job: a job that started anyway could lose its workspace to a prune that is still deleting.
# A failed job shows up and reruns; a half-deleted workspace does not.
state=${STATE_DIR:-/var/lib/runner-prune}
exec 9>"$state/lock"
if ! flock -w "${GATE_WAIT:-1800}" 9; then
  echo "runner-prune-gate: waited ${GATE_WAIT:-1800} seconds for a prune and the lock is still held; failing this job" >&2
  exit 1
fi
touch "$state/hook-seen"
exit 0
