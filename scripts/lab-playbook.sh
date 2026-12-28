#!/usr/bin/env bash
# lab-playbook — run one allowlisted playbook against the Proxmox nodes (PET-861, phase 2).
#
#   scripts/lab-playbook.sh check <playbook.yml>   # ansible-playbook --check
#   scripts/lab-playbook.sh apply <playbook.yml>   # a real run
#
# scripts/lab-action.sh calls this after it has signed the lab-runner certificate and written the
# ssh config, so it runs only inside a lab-action.yml job. A check runs with no approval. An apply
# runs only in the `lab-write` job, which waits for Pedro's approval in GitHub and runs after a
# clean check at the same commit.
#
# SCOPE. The certificate opens root on pve01, pve02 and pve03 only, so every run is limited to the
# node groups, plus the guest groups scripts/lab-guest-playbooks.txt names for that playbook (PET-898).
# A guest is never reached over SSH: scripts/lab-guest-inventory.py gives it the
# community.proxmox.proxmox_pct_remote connection, which opens SSH to the guest's node with the
# same certificate and runs `pct exec`. The node is read from the cluster's live guest list. scripts/lab-playbook-guard.py refuses a playbook that is not in
# scripts/lab-playbooks.txt, or whose tree has an unmarked `check_mode` that is not true, because
# such a task runs for real inside a check.
#
# OUTPUT. No --diff, and the guard refuses a task-level `diff`, because diffs print file contents
# into a public log. The last line is the summary lab-action.sh requires: hosts in the recap out of
# the hosts the playbook targets, changed, skipped, failed and unreachable, read from PLAY RECAP.
# The target count comes from `ansible-playbook --list-hosts` in the same container, so a run
# that missed a host it should have reached, or had any failed or unreachable host, exits
# non-zero, and so does a playbook that targets no node. A check skips command and shell tasks,
# which is where most guest steps live, so a check's changed=0 is not a promise.
#
# PARAMIKO. The guest connection plugin uses paramiko, not ssh, so it ignores the generated ssh config.
# It reads host keys from /etc/ssh/ssh_known_hosts, which receives the same pinned file, and it loads
# the certificate that sits beside the private key as lab_runner-cert.pub. Host-key checking stays on.
# The certificate has no pty extension (ssh.tf, "No pty"), and the plugin asks for one by default, which
# the node refuses with "Channel closed" (first live run, 49237883273). PTY=false drops the request. A
# guest play then needs no sudo, which wants a pty: `pct exec` already runs as root.
#
# PINS. The image starts from python:3.12-slim by digest and installs
# scripts/lab-ansible-requirements.txt with hashes. The `ansible` package there bundles the
# collections at fixed versions, so the build reads nothing from Galaxy. The one floating input is
# the Debian openssh-client package, which carries no Ansible code. So a check and its apply, at
# the same commit, run the same Ansible and collections.
#
# INPUT. The playbook name is checked against a fixed pattern and the allowlist before anything
# else, and reaches the container's shell only as a positional argument, never as shell source.
#
# Needs: HOME holding .ssh/config, lab_runner and lab_runner-cert.pub (lab-action.sh), docker, and
# the pinned known_hosts file.
set -euo pipefail

MODE="${1:-}"
NAME="${2:-}"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
KNOWN_HOSTS="${LAB_KNOWN_HOSTS:-/etc/ssh/lab-node-known-hosts}"
LIMIT='proxmox:pve_new:pve_gpu'
GUEST_FILE="$REPO_ROOT/scripts/lab-guest-playbooks.txt"

case "$MODE" in
  check) FLAGS=--check ;;
  apply) FLAGS= ;;
  *) echo "REFUSED: mode '$MODE' is not check or apply." >&2; exit 2 ;;
esac
# Refuse a malformed or unlisted name here, with no PyYAML needed, before it reaches Docker.
if ! [[ "$NAME" =~ ^([a-z0-9][a-z0-9-]*/)?[a-z0-9][a-z0-9-]*\.yml$ ]] \
   || ! sed -e 's/#.*//' -e 's/[[:space:]]//g' "$REPO_ROOT/scripts/lab-playbooks.txt" | grep -qxF "$NAME"; then
  echo "REFUSED: '$NAME' is not a playbook name in scripts/lab-playbooks.txt." >&2
  exit 2
fi
# GUEST GROUPS. A playbook reaches guests only when scripts/lab-guest-playbooks.txt names it, with the
# groups it may reach. The name passed the allowlist above, so it is also reviewed as a node
# playbook. A malformed group list refuses the run, and a playbook with no line reaches nodes only.
GUEST_GROUPS=
if [ -r "$GUEST_FILE" ]; then
  # One line per playbook with exactly two fields; anything else refuses, so a typo never reads as "nodes only".
  if sed -e 's/#.*//' "$GUEST_FILE" | awk -v n="$NAME" '$1 == n && NF != 2 {bad=1} END {exit !bad}'; then
    echo "REFUSED: scripts/lab-guest-playbooks.txt needs '<playbook> <groups>' for $NAME." >&2; exit 2
  fi
  GUEST_GROUPS="$(sed -e 's/#.*//' "$GUEST_FILE" | awk -v n="$NAME" '$1 == n {print $2}')"
  if [ -n "$GUEST_GROUPS" ]; then
    [[ "$GUEST_GROUPS" =~ ^[a-z0-9_]+\??(:[a-z0-9_]+\??)*$ ]] \
      || { echo "REFUSED: the guest groups for $NAME in scripts/lab-guest-playbooks.txt are malformed." >&2; exit 2; }
    LIMIT="$LIMIT:${GUEST_GROUPS//\?/}"
  fi
fi
# The full guard needs PyYAML. The runner may not have it, so the image runs the guard again below.
if python3 -c 'import yaml' 2>/dev/null; then
  python3 "$REPO_ROOT/scripts/lab-playbook-guard.py" "$NAME" || exit 2
fi

# WINDOW VARIABLES. Only lab-window sets these, and only for base/patch-guests.yml. Each value is a
# comma list of VMIDs and nothing else, so no value reaches Ansible as anything but integers.
EXTRA=
if [ -n "${LAB_PATCH_ONLY:-}${LAB_PATCH_KNOWN:-}" ]; then
  [ "$NAME" = base/patch-guests.yml ] || { echo "REFUSED: window variables apply only to base/patch-guests.yml." >&2; exit 2; }
  for v in "${LAB_PATCH_ONLY:-1}" "${LAB_PATCH_KNOWN:-1}"; do
    [[ "$v" =~ ^[0-9]+(,[0-9]+)*$ ]] || { echo "REFUSED: window variables must be comma-separated VMIDs." >&2; exit 2; }
  done
  EXTRA="{\"security_patch_only_vmids\":[${LAB_PATCH_ONLY:-}],\"security_patch_known_vmids\":[${LAB_PATCH_KNOWN:-}],\"security_patch_require_fresh_backup\":true}"
fi

# CVE INVENTORY (PET-1052). This run is always limited, so it tells the play to accept that and to
# list the hosts it did not read. Constants only.
if [ "$NAME" = observability/collect-cve-inventory.yml ]; then
  EXTRA='{"cve_lab_run":true,"cve_allow_partial":true}'
fi

# VILLAIN VARIABLES (PET-954). Only lab-action.sh's villain_strike and villain_undo set LAB_VILLAIN,
# and only for a villain playbook. A villain playbook in any other apply is refused, so
# playbook_apply cannot run one. The seed is digits only. In check mode a strike gets only its seed,
# so the check prints the pick the strike will make, and an undo gets villain_undo, so its own path
# is the one checked. Only an apply of a strike gets villain_enabled.
VILLAIN_PLAY=
[[ "$NAME" =~ ^villain/ ]] && VILLAIN_PLAY=1
if [ -n "${LAB_VILLAIN:-}" ]; then
  [ -n "$VILLAIN_PLAY" ] && [ -z "$EXTRA" ] \
    || { echo "REFUSED: villain variables apply only to a villain playbook." >&2; exit 2; }
  if [ -n "${LAB_VILLAIN_SEED:-}" ]; then
    [ "$LAB_VILLAIN" = strike ] && [[ "$LAB_VILLAIN_SEED" =~ ^[0-9]{1,10}$ ]] \
      || { echo "REFUSED: the villain seed must be digits, on a strike only." >&2; exit 2; }
  fi
  SEED_JSON=
  [ -n "${LAB_VILLAIN_SEED:-}" ] && SEED_JSON="\"villain_seed\":\"$LAB_VILLAIN_SEED\""
  case "$LAB_VILLAIN:$MODE" in
    strike:apply) EXTRA="{\"villain_enabled\":true${SEED_JSON:+,$SEED_JSON}}" ;;
    strike:check) [ -n "$SEED_JSON" ] && EXTRA="{$SEED_JSON}" ;;
    undo:apply|undo:check) EXTRA='{"villain_undo":true}' ;;
    *) echo "REFUSED: LAB_VILLAIN must be strike or undo." >&2; exit 2 ;;
  esac
elif [ -n "$VILLAIN_PLAY" ] && [ "$MODE" = apply ]; then
  echo "REFUSED: a villain playbook applies only through villain_strike or villain_undo." >&2
  exit 2
fi
# The kill switch as the job read it at start (lab-action.yml passes vars.VILLAINS_ENABLED). Only a
# villain playbook gets it, with LAB_ACTION_VILLAIN=1, and guard.py honours the snapshot only with
# that marker. Unset or empty means off, and guard.py accepts only the exact word true.
SWITCH_ENV=()
if [ -n "$VILLAIN_PLAY" ]; then
  SWITCH_ENV=(-e "VILLAINS_SWITCH_SNAPSHOT=${VILLAINS_SWITCH_SNAPSHOT:-}" -e LAB_ACTION_VILLAIN=1)
fi
# A villain apply runs in a container with a fixed name, so lab-action.yml's cancel step can remove
# it: a cancel signals only the step's own process, and the container belongs to dockerd.
NAME_ARGS=()
CNAME=
if [ -n "$VILLAIN_PLAY" ] && [ "$MODE" = apply ] && [ -n "${GITHUB_RUN_ID:-}" ]; then
  CNAME="lab-villain-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT:-1}-${LAB_VILLAIN}"
  [[ "$CNAME" =~ ^lab-villain-[0-9]+-[0-9]+-(strike|undo)$ ]] || { echo "REFUSED: bad run id for the container name." >&2; exit 2; }
  NAME_ARGS=(--name "$CNAME")
fi

for f in "$HOME/.ssh/config" "$HOME/.ssh/lab_runner" "$HOME/.ssh/lab_runner-cert.pub" "$KNOWN_HOSTS"; do
  [ -r "$f" ] || { echo "ABORT: $f is missing; run this through scripts/lab-action.sh." >&2; exit 1; }
done

OUT="$(mktemp)"
LIVE=
TAG="lab-ansible:$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo local)-$$"
cleanup() {
  [ -z "$CNAME" ] || docker rm -f "$CNAME" >/dev/null 2>&1 || true
  rm -f "$OUT" "$LIVE"; docker image rm -f "$TAG" >/dev/null 2>&1 || true
}
trap cleanup EXIT
# A TERM or INT ends the run here, and the EXIT trap removes the container with it.
trap 'exit 143' TERM
trap 'exit 130' INT

# The live guest list, read before the container starts, from the first node that answers over the
# pinned host keys. An empty or unreadable list stops the run: a guest with no node cannot be reached.
if [ -n "$GUEST_GROUPS" ]; then
  LIVE="$(mktemp)"
  chmod 644 "$LIVE"
  for n in pve03 pve02 192.168.50.12; do
    if ssh -F "$HOME/.ssh/config" -o BatchMode=yes -o ConnectTimeout=10 "$n" \
        'pvesh get /cluster/resources --type vm --output-format json' > "$LIVE" 2>/dev/null \
       && python3 -c 'import json,sys; sys.exit(0 if len(json.load(open(sys.argv[1]))) > 0 else 1)' "$LIVE" 2>/dev/null; then
      echo "lab-playbook: read the live guest list from $n"
      break
    fi
    : > "$LIVE"
  done
  [ -s "$LIVE" ] || { echo "ABORT: no node returned the cluster's guest list." >&2; exit 1; }
fi

# Stage 1, with no certificate anywhere in reach: build an image holding the ssh client,
# ansible-core and the collections. Every install script from apt, pip and Galaxy runs here, so
# none of them can read the certificate.
docker build -q -t "$TAG" -f - "$REPO_ROOT/scripts" > /dev/null <<'DOCKERFILE' || { echo "ABORT: could not build the Ansible image." >&2; exit 1; }
FROM python:3.12-slim@sha256:4840d514c583a4d3d8cad3940e68dee6f0f6f3635c12fcd0a3d74c21a5b93a54
RUN apt-get update -q && apt-get install -y -q --no-install-recommends openssh-client \
 && rm -rf /var/lib/apt/lists/*
COPY lab-ansible-requirements.txt /tmp/requirements.txt
RUN pip install -q --no-cache-dir --require-hashes --no-deps -r /tmp/requirements.txt && pip check
DOCKERFILE

# Stage 2: run the play from that image on the host network, so its connections leave from the
# runner's own address, which the certificate's source-address names. It keeps one capability,
# DAC_OVERRIDE, because root in the container must read the runner user's 0600 key, and gains no
# privilege. ANSIBLE_SSH_ARGS replaces ansible.cfg's ssh_args, so the generated config, with
# strict host-key checking, governs every connection. The guard runs again here, at the same
# commit, before Ansible starts. Then `--list-hosts` prints the hosts the play targets, between
# two markers, for the count below. The name arrives as $1, and the key path and flags as $2
# and $3, so none of them is parsed as shell source.
# shellcheck disable=SC2016 # the single quotes keep $1, $2 and $3 for the container's shell
INNER='python3 /repo/scripts/lab-playbook-guard.py "$1" || exit 2
OVERLAY=
if [ -n "$GUEST_GROUPS" ]; then
  python3 /repo/scripts/lab-guest-inventory.py --groups "$GUEST_GROUPS" --live /lab-live.json --key "$2" \
    --out /tmp/lab-guests.yml || exit 2
  OVERLAY=/tmp/lab-guests.yml
fi
echo "--- lab-playbook targets ---"
ansible-playbook -i inventory/ ${OVERLAY:+-i "$OVERLAY"} "playbooks/$1" --limit "$LIMIT" --list-hosts || exit 2
echo "--- lab-playbook targets end ---"
exec ansible-playbook -i inventory/ ${OVERLAY:+-i "$OVERLAY"} "playbooks/$1" --limit "$LIMIT" \
  -e ansible_user=root -e "ansible_ssh_private_key_file=$2" -e ansible_host_key_checking=true ${3:+"$3"} ${4:+-e "$4"}'
set +e
docker run --rm ${NAME_ARGS[@]+"${NAME_ARGS[@]}"} --network host --cap-drop ALL --cap-add DAC_OVERRIDE --security-opt no-new-privileges \
  -v "$REPO_ROOT:/repo:ro" \
  -v "$HOME/.ssh:$HOME/.ssh:ro" \
  -v "$KNOWN_HOSTS:$KNOWN_HOSTS:ro" \
  -v "$KNOWN_HOSTS:/etc/ssh/ssh_known_hosts:ro" \
  ${LIVE:+-v "$LIVE:/lab-live.json:ro"} \
  -w /repo/ansible \
  -e LIMIT="$LIMIT" \
  -e FILEBROWSER_ADMIN \
  -e GUEST_GROUPS="$GUEST_GROUPS" \
  -e ANSIBLE_SSH_ARGS="-F $HOME/.ssh/config -o ControlMaster=auto -o ControlPersist=60s" \
  -e ANSIBLE_TRANSFORM_INVALID_GROUP_CHARS=ignore \
  -e ANSIBLE_PARAMIKO_LOOK_FOR_KEYS=false \
  -e ANSIBLE_PARAMIKO_PTY=false \
  -e ANSIBLE_NOCOLOR=1 \
  -e ANSIBLE_LOCAL_TEMP=/tmp/ansible-local \
  ${SWITCH_ENV[@]+"${SWITCH_ENV[@]}"} \
  "$TAG" sh -c "$INNER" sh "$NAME" "$HOME/.ssh/lab_runner" "$FLAGS" "$EXTRA" \
  2>&1 | tee "$OUT"
RC=${PIPESTATUS[0]}
set -e

# The hosts --list-hosts printed: the indented single words under each play's "hosts (N):".
EXPECTED=$(awk '
  /^--- lab-playbook targets ---$/ {t=1; next}
  /^--- lab-playbook targets end ---$/ {t=0}
  t && /hosts \([0-9]+\):/ {h=1; next}
  t && h && /^ +[^ :]+$/ {seen[$1]=1; next}
  {h=0}
  END {n=0; for (k in seen) n++; print n}' "$OUT")

# PLAY RECAP lines: "<host> : ok=N changed=N unreachable=N failed=N skipped=N ...".
read -r HOSTS CHANGED UNREACH FAILED SKIPPED < <(awk '
  /^PLAY RECAP/ {r=1; next}
  r && / : ok=/ {
    h++
    for (i = 1; i <= NF; i++) {
      split($i, kv, "=")
      if (kv[1] == "changed") c += kv[2]
      if (kv[1] == "unreachable") u += kv[2]
      if (kv[1] == "failed") f += kv[2]
      if (kv[1] == "skipped") s += kv[2]
    }
  }
  END {print h+0, c+0, u+0, f+0, s+0}' "$OUT")

# A check skips command and shell tasks, so a guest step can show as skipped, not changed. The
# summary names the skips, so changed=0 is never read as "nothing will happen".
echo "playbook $MODE $NAME: $HOSTS of $EXPECTED hosts, changed=$CHANGED, skipped=$SKIPPED, failed=$FAILED, unreachable=$UNREACH (ansible exit $RC)"
[ "$EXPECTED" -gt 0 ] && [ "$HOSTS" -eq "$EXPECTED" ] && [ "$FAILED" -eq 0 ] && [ "$UNREACH" -eq 0 ] && [ "$RC" -eq 0 ]
