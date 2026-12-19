#!/usr/bin/env bash
# runner-prune: remove idle job workspaces, old Actions temp files and old Docker layers on a
# self-hosted runner (PET-1117). Installed by ansible/playbooks/services/prune-runners.yml.
#
# ORDER MATTERS. Checking for a job and then deleting leaves the runner free to accept one in
# between. So the script stops the runner listener first, which admits no new job, and checks for a
# running job after the stop. If a job is running it starts the listener again and deletes nothing.
# A trap starts the listener again on every exit, so a failed prune never leaves CI without a runner.
#
# A workspace counts as idle when no file under it changed in WORKSPACE_DAYS days, which reads the
# whole tree, not only the outer directory, whose mtime does not move when a job edits a file inside.
set -euo pipefail

work=${RUNNER_WORK:-/home/runner/actions-runner/_work}
workspace_days=${WORKSPACE_DAYS:-14}
temp_days=${TEMP_DAYS:-2}
docker_hours=${DOCKER_HOURS:-168}

mapfile -t units < <(systemctl list-units --type=service --no-legend --plain 'actions.runner.*' | awk '{print $1}')
if [ "${#units[@]}" -eq 0 ]; then
  echo "runner-prune: FAILED, no actions.runner.* unit found, examined nothing" >&2
  exit 1
fi

restart() { systemctl start "${units[@]}" || echo "runner-prune: FAILED to start ${units[*]}" >&2; }

if pgrep -f 'Runner.Worker' >/dev/null; then
  echo "runner-prune: skipped, a job is running (examined nothing)"
  exit 0
fi

before=$(df -B1 --output=avail / | tail -1 | tr -d ' ')
trap restart EXIT
systemctl stop "${units[@]}"
if pgrep -f 'Runner.Worker' >/dev/null; then
  echo "runner-prune: skipped, a job started before the listener stopped (examined nothing)"
  exit 0
fi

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
  [ -d "$work/_temp" ] && find "$work/_temp" -mindepth 1 -mtime "+${temp_days}" -delete
fi
if command -v docker >/dev/null; then
  docker image prune -af --filter "until=${docker_hours}h" >/dev/null
  docker builder prune -af --filter "until=${docker_hours}h" >/dev/null
fi
apt-get clean
after=$(df -B1 --output=avail / | tail -1 | tr -d ' ')
echo "runner-prune: examined ${work}, removed ${removed} idle and kept ${kept} recent workspaces, freed $((after - before)) bytes, $((after / 1048576)) MiB free"
