#!/bin/sh
# runner-prune-gate: the runner's job-started hook (PET-1117). Installed by
# ansible/playbooks/services/prune-runners.yml and named by ACTIONS_RUNNER_HOOK_JOB_STARTED in the
# runner's .env.
#
# runner-prune holds STATE_DIR/lock for the whole of its deletion. This hook takes the same lock for
# an instant before each job's steps run, so a job that starts during a prune waits for it to end
# and never loses a workspace to it. It then records that the hook ran, which is how runner-prune
# knows the hook is active. It waits 30 minutes at most and then lets the job go, because a stuck
# prune must not stop CI.
state=${STATE_DIR:-/var/lib/runner-prune}
exec 9>"$state/lock"
flock -w 1800 9 || echo "runner-prune-gate: waited 30 minutes for a prune and continued" >&2
touch "$state/hook-seen"
exit 0
