#!/usr/bin/env bash
# lab-patch-window.sh: the weekly guest patch, run over the lab-patch principal (PET-1260).
#
#   scripts/lab-patch-window.sh <batch>
#
# lab-action.sh runs it for playbook_window, with LAB_PATCH_ONLY and LAB_PATCH_KNOWN set from
# scripts/lab-window-batches.txt, after it signs a lab-patch certificate and writes an ssh config
# whose node user is lab-patch. Each node runs roles/lab-read's lab-patch tool and nothing else, so
# this script does what base/patch-guests.yml did, one fixed verb at a time:
#
#   1. `lab-patch guests` lists the node's guests. A running guest on no batch line fails the node.
#   2. The batch guests running on the node are chosen, in batch order.
#   3. `lab-patch gate` refuses a guest with no fresh backup. A stale gate fails the node.
#   4. `lab-patch patch apply <vmid>` patches each chosen guest and prints its RESULT line.
#   5. A guest with no RESULT line, a non-zero exit or updates left fails the node.
#
# It prints the lines scripts/lab-window.py verify reads (Chosen, GATE, Rows by vmid) in the same
# shape as the playbook did, and ends with one summary line. As in the playbook, which ran one node
# at a time, the first node that fails stops the run, so the nodes after it are not counted.
#
# Bash, not Bun: this runs in the unattended lab-window job on the homelab runner, and Bash keeps
# that job from downloading a toolchain.
set -uo pipefail

BATCH="${1:-}"
[[ "$BATCH" =~ ^[a-z0-9-]{1,40}$ ]] || { echo "REFUSED: name a batch from scripts/lab-window-batches.txt." >&2; exit 2; }
IDS_RE='^[0-9]{3,9}(,[0-9]{3,9})*$'
[[ "${LAB_PATCH_ONLY:-}" =~ $IDS_RE ]] && [[ "${LAB_PATCH_KNOWN:-}" =~ $IDS_RE ]] \
  || { echo "REFUSED: LAB_PATCH_ONLY and LAB_PATCH_KNOWN must be comma lists of guest ids." >&2; exit 2; }

# The playbook's defaults, kept as they were: a 30-hour backup age, 223 and 249 exempt (no backup
# job by design), and a weekly age for 244 and 247.
MAX_AGE_H=30
NO_BACKUP_OK=223,249
OVERRIDES=244:192,247:192
# Node name and address. lab-action.sh's ssh config holds the user, the certificate and the pinned
# host keys for each address.
NODES="${LAB_PATCH_NODES:-pve01=192.168.50.12 pve02=192.168.50.11 pve03=192.168.50.10}"

IFS=, read -r -a ONLY <<<"$LAB_PATCH_ONLY"
IFS=, read -r -a KNOWN <<<"$LAB_PATCH_KNOWN"
in_list() { local x="$1"; shift; local y; for y in "$@"; do [ "$x" = "$y" ] && return 0; done; return 1; }
pylist() { local IFS=,; local s="$*"; printf '[%s]' "${s//,/, }"; }
# Run one lab-patch verb on a node. stdin is closed: the node reads the patch script from its own
# copy, never from this runner.
node() { ssh -n -o BatchMode=yes -o ConnectTimeout=15 "$1" lab-patch "${@:2}"; }

total=0 done_n=0 changed=0 failed=0 unreach=0
for pair in $NODES; do total=$((total + 1)); done

for pair in $NODES; do
  name="${pair%%=*}" addr="${pair#*=}"
  listing="$(node "$addr" guests)"; rc=$?
  if [ $rc -eq 255 ]; then
    echo "$name: unreachable (ssh exit 255)"; unreach=$((unreach + 1)); break
  elif [ $rc -ne 0 ]; then
    echo "$name: lab-patch guests failed (exit $rc)"; failed=$((failed + 1)); break
  fi
  running=() listed=0
  while read -r vmid status _; do
    [[ "$vmid" =~ ^[0-9]+$ ]] || continue
    listed=$((listed + 1))
    [ "$status" = running ] && running+=("$vmid")
  done <<<"$listing"

  unknown=()
  for v in "${running[@]}"; do in_list "$v" "${KNOWN[@]}" || unknown+=("$v"); done
  if [ ${#unknown[@]} -gt 0 ]; then
    echo "$name: running guests $(pylist "${unknown[@]}") are on no line of scripts/lab-window-batches.txt. Add them there, as a batch or as skip; no guest is patched on this node until you do."
    failed=$((failed + 1)); break
  fi

  chosen=() down=()
  for v in "${ONLY[@]}"; do if in_list "$v" "${running[@]}"; then chosen+=("$v"); else down+=("$v"); fi; done
  echo "$name: Chosen: $(pylist "${chosen[@]}"). Not running on this node: $(pylist "${down[@]}")"

  if [ ${#chosen[@]} -eq 0 ]; then
    echo "GATE|skipped|no backup gate on this run, or no chosen guest on this node"
  else
    ids="$(IFS=,; echo "${chosen[*]}")"
    gate="$(node "$addr" gate "$MAX_AGE_H" "$ids" "$NO_BACKUP_OK" "$OVERRIDES")"; rc=$?
    echo "$gate"
    if [ $rc -ne 0 ]; then
      echo "$name: the backup gate refused (exit $rc); no guest on this node was patched."
      [ $rc -eq 255 ] && unreach=$((unreach + 1)) || failed=$((failed + 1))
      break
    fi
  fi

  rows="" read_n=0 noapt=0 reboot=0 bad=0
  for v in "${chosen[@]}"; do
    out="$(node "$addr" patch apply "$v")"; rc=$?
    row="$(printf '%s\n' "$out" | tail -n 1)"
    row="${row//\'/}"
    [ $rc -eq 0 ] || bad=$((bad + 1))
    if [[ "$row" == RESULT\|* ]]; then
      read_n=$((read_n + 1))
      [[ "$row" == *"|patched=0|"* ]] || changed=$((changed + 1))
      [[ "$row" == *security=na* ]] && noapt=$((noapt + 1))
      [[ "$row" == *reboot=yes* ]] && reboot=$((reboot + 1))
      [[ "$row" == *"remaining=0|"* || "$row" == *security=na* ]] || bad=$((bad + 1))
    else
      bad=$((bad + 1))
    fi
    rows="${rows:+$rows, }$v: '${row#RESULT|}'"
  done
  echo "$name: listed $listed guests, read $read_n of ${#chosen[@]} chosen, skipped 0 by request, $noapt with no apt (not patched), $reboot need a reboot. Rows by vmid: {$rows}"
  if [ $read_n -ne ${#chosen[@]} ] || [ $bad -ne 0 ]; then
    echo "$name: a guest returned no RESULT line, a non-zero exit or updates left; no guest counts as patched on this node until every chosen guest reports."
    failed=$((failed + 1)); break
  fi
  done_n=$((done_n + 1))
done

RC=0; [ $((failed + unreach)) -eq 0 ] || RC=2
echo "patch window $BATCH: $done_n of $total nodes, changed=$changed, skipped=0, failed=$failed, unreachable=$unreach (exit $RC)"
exit $RC
