#!/bin/bash
# staging-power (node side) — the one command the `staging-power` SSH certificate may run on pve03.
#
# The Vault SSH role fixes this script as the certificate's command (vault-config/staging-power.tf),
# so the caller's own command arrives in SSH_ORIGINAL_COMMAND. Only these words pass: status,
# clock, start, start-manual, stop, teardown, reap, sites, and site-on, site-off and site-reset with one site name.
# They act on container 249 and nothing else, and only while that container is still named
# staging-249, so a reused VMID is never touched.
#
# A site's clock marker is a file here, /var/lib/staging-power/site-<name>, holding the epoch
# second its clock started. It lives on the node so a stopped box still has it.
#
# Every success prints one line that starts with `staging-249:`, and every refusal exits non-zero.
set -euo pipefail

VMID=249
NAME=staging-249
cmd="${SSH_ORIGINAL_COMMAND:-}"

site=""
case "$cmd" in
  status | clock | start | start-manual | stop | teardown | reap | sites) ;;
  "site-on "* | "site-off "* | "site-reset "*)
    site="${cmd#* }"
    cmd="${cmd%% *}"
    case "$site" in
      "" | *[!a-z0-9-]* | *" "*) echo "staging-power: refused site name '$site'." >&2; exit 2 ;;
    esac ;;
  *) echo "staging-power: refused '$cmd'. Only status, clock, start, start-manual, stop, teardown, reap, sites, site-on, site-off and site-reset are allowed." >&2; exit 2 ;;
esac

if ! pct config "$VMID" 2>/dev/null | grep -qx "hostname: $NAME"; then
  echo "staging-power: container $VMID is not named $NAME on this node." >&2
  exit 3
fi

state() { pct status "$VMID" | sed 's/^status: //'; }

# One command at a time. staging-power.py (start, site-on, stop) and staging-reap.timer (reap) both
# change the box and its clock markers, and a reap that read an expired marker must not stop the
# box while a renewal writes a fresh one. Every word takes this lock for its whole run, so the two
# transactions never overlap. A command that waits LOCK_WAIT_S seconds without it exits 6.
LOCK_WAIT_S=60
mkdir -p /var/lib/staging-power
exec 9> /var/lib/staging-power/lock
if ! flock -w "$LOCK_WAIT_S" 9; then
  echo "staging-power: another staging-power command held the lock for $LOCK_WAIT_S s, so '$cmd' did not run." >&2
  exit 6
fi

# systemd forgets a stopped unit's timestamps once it unloads the unit, so the stop time also lives
# in a file here. `start` removes it, and `stop`, `teardown` and a `clock` that finds no other
# record write it. A file that is missing for a stopped box is filled with the time of this look,
# so a push that arrived earlier never counts as newer than the shutdown.
STOPPED=/var/lib/staging-power/stopped-$VMID
mark_stopped() { mkdir -p "$(dirname "$STOPPED")" && date +%s > "$STOPPED"; }

now=$(state)
MARKERS=/var/lib/staging-power

# wake_sites [NAME...] — tell each named site, or every site when none is named, it is on, so one that shows its placeholder forgets its
# live build and the next sync rebuilds it. A box that was just started needs a few seconds before
# `pct exec` answers, so this retries for WAKE_WAIT_S seconds. A failure exits non-zero, with the
# clock markers already written, so a repeat run finishes the job.
WAKE_WAIT_S=60
wake_sites() {
  waited=0
  until pct exec "$VMID" -- /usr/local/sbin/staging-site list >/dev/null 2>&1; do
    if [ "$waited" -ge "$WAKE_WAIT_S" ]; then
      echo "staging-power: $NAME did not answer for $WAKE_WAIT_S s, so its sites were not switched on." >&2; exit 7
    fi
    sleep 2; waited=$((waited + 2))
  done
  if [ "$#" -eq 0 ]; then
    all=$(pct exec "$VMID" -- /usr/local/sbin/staging-site list)
    # shellcheck disable=SC2086 # site names hold no whitespace; staging-sites.json keeps them [a-z0-9-]
    set -- $all
  fi
  [ "$#" -gt 0 ] || { echo "staging-power: $NAME listed no sites, so none was switched on." >&2; exit 8; }
  WOKEN="$*"
  for n in "$@"; do pct exec "$VMID" -- /usr/local/sbin/staging-site on "$n"; done
}

case "$cmd" in
  status) ;;
  sites)
    # Names come from the container's list when it runs, and from the marker files otherwise.
    names=""
    if [ "$now" = running ]; then names=$(pct exec "$VMID" -- /usr/local/sbin/staging-site list); fi
    for f in "$MARKERS"/site-*; do
      if [ -e "$f" ]; then names="$names ${f##*/site-}"; fi
    done
    out="$NAME: sites"
    for n in $(printf '%s\n' $names | sort -u); do
      m=0
      if [ -s "$MARKERS/site-$n" ]; then m=$(cat "$MARKERS/site-$n"); fi
      s=idle
      if [ "$now" = running ] && [ "$(pct exec "$VMID" -- /usr/local/sbin/staging-site shown "$n")" = served ]; then s=served; fi
      out="$out $n=$m:$s"
    done
    echo "$out"
    exit 0 ;;
  # site-on starts a stopped box before it writes the marker, in one locked run. A renewal that
  # arrives just after a reap stopped the box then restarts it, instead of leaving a live clock on
  # a stopped box that no later run would start.
  site-on)
    if [ "$now" != running ]; then pct start "$VMID"; rm -f "$STOPPED"; fi
    # The site forgets its old build before its clock starts. A failed wake exits 7 with no new
    # marker, so the next automatic run still sees a site that needs switching on.
    wake_sites "$site"
    mkdir -p "$MARKERS" && date +%s > "$MARKERS/site-$site"
    echo "$NAME: site $site on"; exit 0 ;;
  site-off)
    [ "$now" = running ] || { echo "staging-power: $NAME is not running, so $site cannot be set to its placeholder." >&2; exit 4; }
    pct exec "$VMID" -- /usr/local/sbin/staging-site off "$site"
    echo "$NAME: site $site off"; exit 0 ;;
  site-reset)
    rm -f "$MARKERS/site-$site"
    if [ "$now" = running ]; then pct exec "$VMID" -- /usr/local/sbin/staging-site off "$site"; fi
    echo "$NAME: site $site reset"; exit 0 ;;
  # When the container last started (while running) or last stopped (while stopped), as epoch
  # seconds, or 0 when running with no start time. A stopped box always reports a time: systemd's,
  # else the recorded file, else now. staging-power.py enforces the 24 h limit and the restart
  # rule from this one number.
  clock)
    prop=InactiveEnterTimestamp
    [ "$now" = running ] && prop=ActiveEnterTimestamp
    ts=$(systemctl show "pve-container@$VMID" -p "$prop" --value 2>/dev/null || true)
    epoch=0
    if [ -n "$ts" ]; then epoch=$(date -d "$ts" +%s 2>/dev/null || echo 0); fi
    if [ "$now" = running ]; then
      rm -f "$STOPPED"
    else
      if [ "$epoch" -gt 0 ]; then
        mkdir -p "$(dirname "$STOPPED")" && echo "$epoch" > "$STOPPED"
      elif [ -s "$STOPPED" ]; then
        epoch=$(cat "$STOPPED")
      else
        mark_stopped
        epoch=$(cat "$STOPPED")
      fi
    fi
    echo "$NAME: $now $epoch"
    exit 0 ;;
  # start only starts the box. staging-power.py's automatic mode uses it, then switches on the sites
  # it chose with site-on, so a site it left idle keeps its placeholder.
  start) if [ "$now" != running ]; then pct start "$VMID"; fi; rm -f "$STOPPED" ;;
  # start-manual is a forced start (staging-power.py start). It starts the box, switches every site on,
  # then writes a clock marker for each, exactly as site-on does. The markers are what reap and the
  # automatic mode read, so a manual start is kept for 24 hours and then expires like any other. A
  # failed wake exits 7 before any marker is written, and a repeated forced start finishes the job.
  start-manual)
    if [ "$now" != running ]; then pct start "$VMID"; fi
    rm -f "$STOPPED"
    wake_sites
    mkdir -p "$MARKERS"
    # The clocks come from the list wake_sites read and checked, never from a second read.
    for n in $WOKEN; do date +%s > "$MARKERS/site-$n"; done ;;
  stop) if [ "$now" = running ]; then pct shutdown "$VMID" --timeout 90; mark_stopped; fi ;;
  # reap is the box's own timer (staging-reap.timer, every 2 minutes). It stops a running box when no
  # site's clock has time left, so the box never waits for a GitHub schedule run to stop it. A site's
  # clock has time left while its marker is under MAX_UP_S old, the same 24 hours staging-power.py
  # enforces. A missing or unreadable marker counts as no time. A box started less than REAP_GRACE_S
  # ago is kept, because staging-power starts it and then writes the marker a moment later. A running
  # box with no readable start time is kept and the command exits 5, so a gap in the read never stops
  # a box on a guess. Every outcome prints how many markers it examined.
  reap)
    MAX_UP_S=86400
    REAP_GRACE_S=600
    if [ "$now" != running ]; then
      echo "$NAME: reap examined 0 site clock(s); the box is $now, so nothing to stop"; exit 0
    fi
    ts=$(systemctl show "pve-container@$VMID" -p ActiveEnterTimestamp --value 2>/dev/null || true)
    started=0
    if [ -n "$ts" ]; then started=$(date -d "$ts" +%s 2>/dev/null || echo 0); fi
    t=$(date +%s)
    if [ "$started" -le 0 ]; then
      echo "$NAME: reap examined 0 site clock(s) and kept the box: its start time could not be read" >&2; exit 5
    fi
    if [ $((t - started)) -lt "$REAP_GRACE_S" ]; then
      echo "$NAME: reap examined 0 site clock(s) and kept the box: it started $((t - started)) s ago, inside the $REAP_GRACE_S s grace"; exit 0
    fi
    total=0; live=0
    for f in "$MARKERS"/site-*; do
      [ -e "$f" ] || continue
      total=$((total + 1))
      m=$(cat "$f" 2>/dev/null || echo 0)
      case "$m" in "" | *[!0-9]*) m=0 ;; esac
      if [ $((t - m)) -lt "$MAX_UP_S" ]; then live=$((live + 1)); fi
    done
    if [ "$live" -gt 0 ]; then
      echo "$NAME: reap kept the box: $live of $total site clock(s) have time left"; exit 0
    fi
    # Put every site back on its placeholder first, as the controller's expiry path does, so a later
    # start never serves an expired build. The clock markers stay. A failure here leaves the box
    # running and exits non-zero, and the next tick tries again.
    names=$(pct exec "$VMID" -- /usr/local/sbin/staging-site list)
    for n in $names; do
      pct exec "$VMID" -- /usr/local/sbin/staging-site off "$n"
    done
    pct shutdown "$VMID" --timeout 90
    mark_stopped
    echo "$NAME: reap stopped the box: $total site clock(s) examined, none has time left"; exit 0 ;;
  # A promoted site: both sites go back to their placeholder page, then the box stops. A box that
  # is already stopped is left alone, because reaching its files would mean starting it.
  teardown)
    if [ "$now" = running ]; then
      pct exec "$VMID" -- /usr/local/sbin/staging-reset
      rm -f "$MARKERS"/site-*
      pct shutdown "$VMID" --timeout 90
      mark_stopped
    fi ;;
esac
echo "$NAME: $(state)"
