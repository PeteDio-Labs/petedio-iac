#!/usr/bin/env bash
# runner-prune: remove idle job workspaces, old Actions temp files and old Docker layers on a
# self-hosted runner (PET-1117). Installed by ansible/playbooks/services/prune-runners.yml.
#
# NO LISTENER STOP. Stopping the runner service cancels an accepted job (the service's shutdown
# handler signals the listener, which cancels its worker). So this script never stops it. It takes
# STATE_DIR/lock for the whole of its work, and the runner's job-started hook (runner-prune-gate)
# takes the same lock before a job's steps run. A job that starts during the prune waits for it.
# Inside the lock the script checks for a running worker and skips if it finds one.
#
# THE HOOK MUST BE PROVEN. The script deletes only when STATE_DIR/hook-seen is newer than the
# runner's .env, which means a job ran through the hook since the hook was configured. Until then it
# prints a skip line and exits 0, because a first run is not a failure, and the line says why.
#
# A workspace counts as idle when no file under it changed in WORKSPACE_DAYS days. That reads the
# whole tree, because the outer directory's mtime does not move when a job edits a file inside.
set -euo pipefail

work=${RUNNER_WORK:-/home/runner/actions-runner/_work}
runner_env=${RUNNER_ENV:-/home/runner/actions-runner/.env}
state=${STATE_DIR:-/var/lib/runner-prune}
workspace_days=${WORKSPACE_DAYS:-14}
temp_days=${TEMP_DAYS:-2}
docker_hours=${DOCKER_HOURS:-168}

# The runner's hook opens this file for writing too. The play creates it root:runner 0664 in a root-owned
# directory. If it is missing, create it the same way, because a root-owned 0644 lock would fail every job's hook.
if [ ! -e "$state/lock" ]; then
  : > "$state/lock"
  chown root:runner "$state/lock" 2>/dev/null || true
  chmod 0664 "$state/lock"
fi
exec 9>"$state/lock"
if ! flock -n 9; then
  echo "runner-prune: skipped, another prune holds the lock (examined nothing)"
  exit 0
fi
if pgrep -f 'Runner.Worker' >/dev/null; then
  echo "runner-prune: skipped, a job is running (examined nothing)"
  exit 0
fi
if [ ! -e "$state/hook-seen" ] || [ ! "$state/hook-seen" -nt "$runner_env" ]; then
  echo "runner-prune: skipped, no job has run through the job-started hook since ${runner_env} changed (examined nothing)"
  exit 0
fi

before=$(df -B1 --output=avail / | tail -1 | tr -d ' ')
removed=0
kept=0
if [ -d "$work" ]; then
  while IFS= read -r -d '' d; do
    if [ -z "$(find "$d" -newermt "-${workspace_days} days" -print -quit)" ]; then
      rm -rf --one-file-system -- "$d"; removed=$((removed + 1))
    else
      kept=$((kept + 1))
    fi
  done < <(find "$work" -mindepth 1 -maxdepth 1 -type d ! -name '_*' -print0)
  if [ -d "$work/_temp" ]; then find "$work/_temp" -mindepth 1 -mtime "+${temp_days}" -delete; fi
fi
if command -v docker >/dev/null; then
  docker image prune -af --filter "until=${docker_hours}h" >/dev/null
  docker builder prune -af --filter "until=${docker_hours}h" >/dev/null
fi
apt-get clean
after=$(df -B1 --output=avail / | tail -1 | tr -d ' ')
echo "runner-prune: examined ${work}, removed ${removed} idle and kept ${kept} recent workspaces, freed $((after - before)) bytes, $((after / 1048576)) MiB free"
