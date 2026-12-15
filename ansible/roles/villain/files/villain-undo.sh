#!/bin/sh
# villain-undo <vmid>: put one Lab Villains decoy back and cancel its dead-man. Safe to run twice.
# Refuses any container whose hostname is not decoy-<group>-<vmid>, or that has a NIC off the
# private bridge vmbr66, so a typo cannot start or touch a real guest. Installed by roles/villain;
# the dead-man timer, the strike play's always-undo and the manual undo all run it.
#
# It takes the same kernel lock as villain-strike, so an undo never lands between a strike's
# checks, its arm and its fault. The kernel drops the lock when the process exits.
set -eu
vmid="${1:?usage: villain-undo <vmid>}"
case "$vmid" in ''|*[!0-9]*) echo "villain-undo: REFUSED: vmid must be digits" >&2; exit 2 ;; esac
exec 9>/run/lab-villains.lock
if ! flock -w 120 9; then
  echo "villain-undo: FAILED: a strike held the lock for 120 s" >&2
  exit 1
fi
conf=$(pct config "$vmid")
if ! printf '%s\n' "$conf" | grep -Eq "^hostname: decoy-(dc|marvel)-${vmid}$"; then
  echo "villain-undo: REFUSED: $vmid is not a decoy" >&2
  exit 2
fi
if ! printf '%s\n' "$conf" | grep -Eq '^net[0-9]+:' \
   || printf '%s\n' "$conf" | grep -E '^net[0-9]+:' | grep -Evq 'bridge=vmbr66(,|$)'; then
  echo "villain-undo: REFUSED: $vmid has a NIC off vmbr66" >&2
  exit 2
fi
if ! pct status "$vmid" | grep -q "status: running"; then
  pct start "$vmid"
fi
# A container that is still booting refuses pct exec. Retry for up to a minute.
tries=0
# Clean takes out the apt faults and the held package lock, so a decoy that was never stopped is
# also put back.
# Bane's and Ultron's loads run as one process group whose leader's command line names villain-load;
# cleanup ends the group, and only a group with that name. Ultron's fill file goes too.
# The lock holder is one perl process. It ends only when it is gone, so cleanup waits for that and
# fails when the process outlives ten seconds, and the retry loop below tries again.
clean='rm -f /etc/apt/apt.conf.d/99villain /var/villain-fill; if [ -f /run/villain-load.pid ]; then p=$(cat /run/villain-load.pid); if grep -qa villain-load "/proc/$p/cmdline" 2>/dev/null; then echo "villain-undo: the load was still running; ending it"; kill -- "-$p"; i=0; while [ -d "/proc/$p" ]; do i=$((i+1)); [ "$i" -ge 10 ] && exit 1; sleep 1; done; else echo "villain-undo: the load had already ended before the undo"; fi; rm -f /run/villain-load.pid; fi; if [ -f /run/villain-hold.pid ]; then p=$(cat /run/villain-hold.pid); if grep -qa perl "/proc/$p/cmdline" 2>/dev/null; then kill "$p"; i=0; while [ -d "/proc/$p" ]; do i=$((i+1)); [ "$i" -ge 10 ] && exit 1; sleep 1; done; fi; rm -f /run/villain-hold.pid; fi; true'
# kill-service stops ssh.socket as well as ssh, because the decoys socket-activate sshd. Start the
# socket again where it is enabled, then the service, which takes the socket's descriptor.
sshup='if systemctl is-enabled --quiet ssh.socket 2>/dev/null; then systemctl start ssh.socket || exit 1; fi; systemctl start ssh'
# Each pct exec gets 20 s, then KILL 5 s later: a starved decoy can hang one, and the restart below must
# still be reached. Eight tries take at most about 9 minutes, so a 5-minute hold plus the undo ends
# inside the 15-minute dead-man.
until timeout -k 5 20 pct exec "$vmid" -- sh -c "$clean" && timeout -k 5 20 pct exec "$vmid" -- sh -c "$sshup" \
      && timeout -k 5 20 pct exec "$vmid" -- systemctl is-active --quiet ssh; do
  tries=$((tries + 1))
  # A decoy starved by Bane or Ultron can refuse pct exec. A throwaway decoy is cheaper to restart
  # than to wait on: after three failed tries, stop and start it once, which ends every process.
  if [ "$tries" -eq 3 ]; then
    echo "$(date -Is) undo $vmid: cleanup failed 3 times; restarting the decoy" >> /var/log/villain.log
    pct stop "$vmid" || true
    pct start "$vmid" || true
  fi
  if [ "$tries" -ge 8 ]; then
    echo "$(date -Is) undo $vmid FAILED: cleanup or sshd not done after $tries tries" >> /var/log/villain.log
    echo "villain-undo: FAILED: cleanup or sshd on $vmid failed after $tries tries" >&2
    exit 1
  fi
  sleep 5
done
# Ultron's disk-fill grew the decoy's image file on the node. fstrim hands the freed blocks back. A
# failure here leaves the space inside the capped image, so it is logged and does not fail the undo.
if ! pct fstrim "$vmid" >/dev/null 2>&1; then
  echo "$(date -Is) undo $vmid: pct fstrim failed; the image keeps its space (capped at its size)" >> /var/log/villain.log
fi
# The decoy is back, so its dead-man has nothing left to do. Under the dead-man itself this stops
# a timer that already fired.
systemctl stop "villain-deadman-${vmid}.timer" 2>/dev/null || true
echo "$(date -Is) undo $vmid ok" >> /var/log/villain.log
