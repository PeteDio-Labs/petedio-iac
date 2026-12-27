#!/bin/sh
# Writes PCI runtime power control for each NVIDIA function. Managed by Ansible: roles/nvidia-runtime-pm.
#   nvidia-runtime-pm on    the card stays powered
#   nvidia-runtime-pm auto  the card may suspend when idle
set -eu
if [ "${1:-}" != on ] && [ "${1:-}" != auto ]; then echo "usage: $0 on or auto" >&2; exit 2; fi
n=0
for d in /sys/bus/pci/devices/*; do
  [ "$(cat "$d/vendor")" = 0x10de ] || continue
  echo "$1" > "$d/power/control"
  echo "${d##*/} control=$(cat "$d/power/control")"
  n=$((n + 1))
done
[ "$n" -gt 0 ] || { echo "no NVIDIA PCI function found" >&2; exit 1; }
