#!/bin/sh
# staging-power (node side) — the one command the `staging-power` SSH certificate may run on pve03.
#
# The Vault SSH role fixes this script as the certificate's command (vault-config/staging-power.tf),
# so the caller's own command arrives in SSH_ORIGINAL_COMMAND. Only these words pass: status,
# clock, start, stop, teardown, sites, and site-on, site-off and site-reset with one site name.
# They act on container 249 and nothing else, and only while that container is still named
# staging-249, so a reused VMID is never touched.
#
# A site's clock marker is a file here, /var/lib/staging-power/site-<name>, holding the epoch
# second its clock started. It lives on the node so a stopped box still has it.
#
# Every success prints one line that starts with `staging-249:`, and every refusal exits non-zero.
set -eu

VMID=249
NAME=staging-249
cmd="${SSH_ORIGINAL_COMMAND:-}"

site=""
case "$cmd" in
  status | clock | start | stop | teardown | sites) ;;
  "site-on "* | "site-off "* | "site-reset "*)
    site="${cmd#* }"
    cmd="${cmd%% *}"
    case "$site" in
      "" | *[!a-z0-9-]* | *" "*) echo "staging-power: refused site name '$site'." >&2; exit 2 ;;
    esac ;;
  *) echo "staging-power: refused '$cmd'. Only status, clock, start, stop, teardown, sites, site-on, site-off and site-reset are allowed." >&2; exit 2 ;;
esac

if ! pct config "$VMID" 2>/dev/null | grep -qx "hostname: $NAME"; then
  echo "staging-power: container $VMID is not named $NAME on this node." >&2
  exit 3
fi

state() { pct status "$VMID" | sed 's/^status: //'; }

# systemd forgets a stopped unit's timestamps once it unloads the unit, so the stop time also lives
# in a file here. `start` removes it, and `stop`, `teardown` and a `clock` that finds no other
# record write it. A file that is missing for a stopped box is filled with the time of this look,
# so a push that arrived earlier never counts as newer than the shutdown.
STOPPED=/var/lib/staging-power/stopped-$VMID
mark_stopped() { mkdir -p "$(dirname "$STOPPED")" && date +%s > "$STOPPED"; }

now=$(state)
MARKERS=/var/lib/staging-power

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
  site-on) mkdir -p "$MARKERS" && date +%s > "$MARKERS/site-$site"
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
  start) if [ "$now" != running ]; then pct start "$VMID"; fi; rm -f "$STOPPED" ;;
  stop) if [ "$now" = running ]; then pct shutdown "$VMID" --timeout 90; mark_stopped; fi ;;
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
