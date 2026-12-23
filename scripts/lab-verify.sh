#!/usr/bin/env bash
# lab-verify — prove the homelab works, hop by hop, from outside it.
#
# Every check answers a question about BEHAVIOUR, not configuration. A service
# that is "active" is not a service that works: sonarr answered 200 for hours
# after the outage while holding 171 file records for files that no longer
# existed, and Uptime Kuma reported a burned machine as healthy because a
# monitor still pointed at an address that had been reassigned.
#
#   ./scripts/lab-verify.sh          # full run
#   ./scripts/lab-verify.sh --quiet  # only failures
set -uo pipefail

PVE02=pve02
PVE03=pve03
# The former ollama-host, a node since PET-528; root, like pve02. Reached by address, not
# by alias: an ssh config written before 2026-09-03 may still map `pve01` to .10, which is
# pve03 now, and every check here would then read pve03 twice.
PVE01=root@192.168.50.12
PI=pi1
QUIET=0; [ "${1:-}" = "--quiet" ] && QUIET=1
PASS=0; FAIL=0; SKIP=0

ok()   { PASS=$((PASS+1)); [ $QUIET -eq 1 ] || printf "  \033[32m✓\033[0m %-42s %s\n" "$1" "${2:-}"; }
bad()  { FAIL=$((FAIL+1)); printf "  \033[31m✗\033[0m %-42s %s\n" "$1" "${2:-}"; }
skip() { SKIP=$((SKIP+1)); [ $QUIET -eq 1 ] || printf "  \033[33m-\033[0m %-42s %s\n" "$1" "${2:-}"; }
sec()  { [ $QUIET -eq 1 ] || printf "\n\033[1m%s\033[0m\n" "$1"; }
# pve01 is reached by address, so no ssh config entry supplies its key. Name it here.
# The ${o[@]+...} form keeps bash 3.2, the Mac's, from failing on an empty array under -u.
on()   { local o=(); [ "$1" = "$PVE01" ] && o=(-i "$HOME/.ssh/id_ed25519_ansible");
         ssh -n -o ConnectTimeout=8 -o BatchMode=yes ${o[@]+"${o[@]}"} "$1" "$2" 2>/dev/null; }

# Find whichever node actually holds a guest, and exec inside it there.
#
# ⚠ NEVER hardcode the node in a check. Guests move: the platform tier left pve02
# for pve03 on 2026-09-04 (PET-334), and the arr stack moved the day before. A
# check pinned to a node does not report "moved" -- it reports the SERVICE as
# broken, because `pct exec` on the wrong host simply fails. That is how a healthy
# Postgres was reported as "not accepting" minutes after it migrated.
#
# pve03 is reached as an unprivileged user, so pct needs sudo there and does not
# on pve02. That asymmetry is the other reason to funnel every exec through here.
node_for() {
  on $PVE02 "pct config $1 >/dev/null 2>&1" && { echo "$PVE02"; return; }
  on $PVE03 "sudo /usr/sbin/pct config $1 >/dev/null 2>&1" && { echo "$PVE03"; return; }
  on $PVE01 "pct config $1 >/dev/null 2>&1" && { echo "$PVE01"; return; }
  echo ""
}
pct_on() {  # node, vmid, command
  if [ "$1" = "$PVE03" ]; then on "$1" "sudo /usr/sbin/pct exec $2 -- $3"
  else on "$1" "pct exec $2 -- $3"; fi
}

sec "Nodes and quorum"
for n in $PVE02 $PVE03 $PVE01; do
  h=$(on $n 'hostname')
  [ -n "$h" ] && ok "$n reachable" "$h" || bad "$n reachable" "no ssh"
done
Q=$(on $PVE02 'pvecm status 2>/dev/null | awk "/Quorate:/{print \$2}"')
[ "$Q" = "Yes" ] && ok "cluster quorate" || bad "cluster quorate" "got '$Q'"
# Three nodes and no QDevice since PET-528. The QDevice was removed to let pve01 join,
# and not re-added: Proxmox advises against one with an odd node count, and three
# votes keep quorum through the loss of any one node. A node that has left still
# leaves the cluster quorate at 2 of 3, so count the members, not only quorum.
N=$(on $PVE02 'pvecm status 2>/dev/null | awk "/^Nodes:/{print \$2}"')
[ "${N:-0}" = "3" ] && ok "cluster members" "3 nodes" || bad "cluster members" "pvecm reports '${N:-nothing}' nodes, expected 3 (pve02, pve03, pve01)"
# ⚠ A NODE WITH NO host.fw DROPS ITS OWN TRAFFIC once the datacenter firewall is on: the
# host firewall defaults to ON with an input policy of DROP. roles/pve-firewall checks every
# node, but only while its play runs, and pve01 joined after it last ran. On 2026-10-23 that
# cut NFS and ping to .12 and left the backup store dark (PET-528). So read every node
# directory the cluster holds, and name how many were read.
FW=$(on $PVE02 'grep -qsE "^enable:[[:space:]]*1" /etc/pve/firewall/cluster.fw && echo on || echo off; for d in /etc/pve/nodes/*/; do n=$(basename "$d"); grep -qsE "^enable:[[:space:]]*0" "$d/host.fw" && echo "ok $n" || echo "missing $n"; done')
FWREAD=$(printf '%s\n' "$FW" | grep -cE '^(ok|missing) ' || true)
FWMISS=$(printf '%s\n' "$FW" | awk '/^missing /{printf "%s ", $2}')
if [ "${FWREAD:-0}" -lt 3 ]; then bad "every node has host.fw" "read ${FWREAD:-0} node directories, expected 3"
elif [ -n "$FWMISS" ] && [ "$(printf '%s\n' "$FW" | head -1)" = "on" ]; then bad "every node has host.fw" "datacenter firewall on, no 'enable: 0' on: $FWMISS"
elif [ -n "$FWMISS" ]; then ok "every node has host.fw" "datacenter firewall off; missing on $FWMISS (run proxmox/configure-pve-firewall.yml before turning it on)"
else ok "every node has host.fw" "$FWREAD nodes read, all enable: 0"; fi
W=$(on $PVE02 'touch /etc/pve/.verify 2>/dev/null && rm -f /etc/pve/.verify && echo yes')
[ "$W" = "yes" ] && ok "/etc/pve writable" || bad "/etc/pve writable" "lost quorum?"

# ── Bridges hold their declared ports (PET-445) ───────────────────────────────
# A NIC that drops off the bus and re-enumerates comes back with NO bridge
# master. `bridge-ports` is applied at `ifup`, not on hotplug, so the config
# stays right while the running state is wrong, and the node loses the LAN.
#
# ⚠ THIS IS INVISIBLE TO EVERY OTHER CHECK HERE, and to every obvious probe on
# the node itself. ethtool reports the link up at full speed, the dongle's link
# light is lit, the bridge still holds its address, and the guests keep running
# and answering each other over the bridge. Only traffic LEAVING the host is
# gone. On 2026-09-15 that took the platform tier down for 45 minutes while
# every signal anyone thought to read stayed green.
#
# Ask /sys which ports a bridge actually has, not what the file says it should.
sec "Bridges hold their declared ports"
BR_CHECK='{ cat /etc/network/interfaces; cat /etc/network/interfaces.d/* 2>/dev/null; } | awk "/^[[:space:]]*iface[[:space:]]+/ { br = \$2 } /^[[:space:]]*bridge[-_]ports[[:space:]]+/ { for (i = 2; i <= NF; i++) if (\$i != \"none\") print br \" \" \$i }" | while read -r br port; do [ -e /sys/class/net/$br/brif/$port ] || echo "$br:$port"; done'
for NODE in $PVE02 $PVE03; do
  # Distinguish "no orphans" from "could not ask" — an unreachable node must not
  # read as a clean bridge. Echo a sentinel so an empty reply is unambiguous.
  BR_OUT=$(on "$NODE" "$BR_CHECK; echo ASKED")
  if [ -z "$BR_OUT" ]; then
    bad "$NODE bridge ports attached" "could not reach node to ask"
  else
    ORPHANS=$(printf '%s\n' "$BR_OUT" | grep -v '^ASKED$' | tr '\n' ' ' | sed 's/ *$//')
    if [ -n "$ORPHANS" ]; then
      bad "$NODE bridge ports attached" "declared but NOT attached: $ORPHANS — run pve-rebridge"
    else
      ok "$NODE bridge ports attached" "every declared bridge-port is a real member"
    fi
  fi
done

# ── Placement (PET-334) ───────────────────────────────────────────────────────
# pve02 is the MEDIA node: it holds the disks, Plex and qBittorrent, and nothing
# else. Everything platform-tier lives on pve03, which has twice the cores and
# ten times the free space, and — the actual reason — is not the node carrying
# the fragile USB storage.
#
# This is asserted rather than assumed because a guest can move without anyone
# deciding it should: an HA failover, a half-finished migration, or a `pct
# migrate` typed against the wrong node. Nothing else here would notice. The
# services would all still answer, from the wrong machine, until pve02 lost a
# USB enclosure and took the platform down with it.
#
# ⚠ Terraform cannot hold this line for you. `node_name` and `datastore_id` both
# force REPLACEMENT on the bpg provider, so a config edit destroys and rebuilds
# the container rather than moving it. Placement is changed with `pct migrate`
# and then reconciled into state — see docs/runbooks/pve03-platform-move.md.
sec "Placement matches intent"
# 110 qbittorrent + 236 plex sit beside the disks; 233 is the pve02 CI runner, one per
# host by design (PET-335);
# 240 is metrics-240, on pve02 per the PET-712 survey and iac#491 (PET-740).
# 246 is ollama-246 on pve01, the only node with GPUs for it (PET-528).
# Everything else belongs on pve03.
INTENT_PVE02="110 236 233 240"
INTENT_PVE01="246"
PLACEMENT=$(on $PVE02 'pvesh get /cluster/resources --type vm --output-format json' 2>/dev/null)
if [ -z "$PLACEMENT" ]; then
  bad "placement readable" "could not read /cluster/resources"
else
  # ⚠ Assign the command substitution to a variable, THEN eval it. Writing
  # `eval "$(python3 <<'"'"'PYEOF'"'"' ...)"` looks equivalent and is not: inside the
  # outer double quotes bash stops honouring the quoted heredoc delimiter, the
  # body is expanded, and the python arrives mangled. It still RUNS -- it printed
  # `101('"'"''"'"')` where the guest name belonged -- so the check reports garbage
  # rather than failing. Found writing this check (PET-334).
  _placement_eval=$(PLACEMENT="$PLACEMENT" WANT02="$INTENT_PVE02" WANT01="$INTENT_PVE01" python3 <<'PYEOF'
import json, os
want02 = set(os.environ["WANT02"].split())
want01 = set(os.environ["WANT01"].split())
rows = json.loads(os.environ["PLACEMENT"])
wrong = []
for r in rows:
    vmid = str(r.get("vmid") or "")
    if not vmid: continue
    node = r.get("node") or ""
    expect = "pve02" if vmid in want02 else "pve01" if vmid in want01 else "pve03"
    if node != expect:
        wrong.append(f"{vmid}({r.get('name','')}) on {node}, want {expect}")
print("WRONG=%s" % json.dumps(";".join(wrong)))
print("NGUESTS=%d" % len(rows))
PYEOF
)
  eval "$_placement_eval"
  if [ -z "$WRONG" ]; then
    ok "every guest on its intended node" "$NGUESTS guests; $INTENT_PVE02 on pve02, $INTENT_PVE01 on pve01"
  else
    IFS=';' read -ra W <<< "$WRONG"
    for w in "${W[@]}"; do bad "misplaced guest" "$w"; done
  fi
fi

sec "Storage"
for p in media downloads; do
  H=$(on $PVE02 "zpool list -H -o health $p")
  [ "$H" = "ONLINE" ] && ok "pool $p" "ONLINE" || bad "pool $p" "${H:-missing}"
done
# failmode=continue means a USB hiccup stalls I/O rather than suspending the
# pool and taking the whole stack with it.
for p in media downloads; do
  F=$(on $PVE02 "zpool get -H -o value failmode $p")
  [ "$F" = "continue" ] && ok "failmode $p" || bad "failmode $p" "got '$F'"
done
# setgid inheritance is what lets one app read what another wrote. It fails
# silently, days later, at import time.
G=$(on $PVE02 'touch /mnt/downloads/.vtest 2>/dev/null && stat -c %g /mnt/downloads/.vtest; rm -f /mnt/downloads/.vtest')
[ "$G" = "100000" ] && ok "setgid inheritance" "new files land in group 100000" \
  || bad "setgid inheritance" "new file got group '${G}', arr apps will not read it"

sec "Services answer"
while IFS='|' read -r name url; do
  [ -z "$name" ] && continue
  c=$(on $PVE02 "curl -s -o /dev/null -w '%{http_code}' -m 8 '$url'")
  case "$c" in 2*|3*|401|403) ok "$name" "HTTP $c";; *) bad "$name" "HTTP ${c:-timeout}";; esac
done <<'EOF'
sonarr|http://192.168.50.15:8989/
radarr|http://192.168.50.16:7878/
prowlarr|http://192.168.50.20:9696/
qbittorrent|http://192.168.50.21:8080/
seerr|http://192.168.50.33:5055/
plex-home|http://192.168.86.253:32400/identity
plex-remote|http://192.168.86.236:32400/identity
authentik|https://auth.pdlab.dev/-/health/live/
plane|http://192.168.50.235:8080/
minio|http://192.168.50.221:9001/
flaresolverr|http://192.168.50.150:8191/
EOF
PGNODE=$(node_for 231)
if [ -z "$PGNODE" ]; then bad "postgres" "guest 231 not found on any node"; else
  PG=$(pct_on "$PGNODE" 231 "pg_isready" | grep -c accepting)
  [ "${PG:-0}" -ge 1 ] && ok "postgres" "accepting connections on $PGNODE" \
    || bad "postgres" "not accepting on $PGNODE"
fi
# Vault speaks HTTPS. The same path over http returns a bare 400 that reads as a
# broken server and is not. The Mac pins the homelab CA rather than asking pve02 to
# skip verification, so a spoofed endpoint cannot report "unsealed" (PET-538).
VAULT_CA="$(dirname "$0")/../environments/homelab/vault-ca.crt"
SEAL=$(curl -sS --cacert "$VAULT_CA" -m 8 https://192.168.50.223:8200/v1/sys/seal-status 2>/dev/null | grep -o '"sealed":[a-z]*')
[ "$SEAL" = '"sealed":false' ] && ok "vault unsealed" || bad "vault" "${SEAL:-unreachable}"

sec "The media pipeline, end to end"
# A root folder the app cannot see is the difference between a library and a
# directory listing.
#
# The arr apps live on pve03 since 2026-09-04, so look for each guest on whichever
# node actually holds it. Hard-coding the node makes this SKIP after a migration,
# and a check that skips silently is worse than one that fails.
for e in "104|sonarr|192.168.50.15:8989|/var/lib/sonarr/config.xml" "105|radarr|192.168.50.16:7878|/var/lib/radarr/config.xml"; do
  IFS='|' read -r id nm addr cfg <<< "$e"
  hostnode=$(node_for "$id")
  [ -z "$hostnode" ] && { bad "$nm" "not found on any node"; continue; }
  k=$(pct_on "$hostnode" "$id" "cat $cfg" | grep -o '<ApiKey>[^<]*' | cut -c9-)
  [ -z "$k" ] && { skip "$nm root folders" "no api key"; continue; }
  n=$(on "$hostnode" "curl -s -m 10 -H 'X-Api-Key: $k' http://$addr/api/v3/rootfolder | grep -c '\"accessible\": *true'")
  [ "${n:-0}" -ge 1 ] && ok "$nm root folders" "$n accessible on $hostnode" || bad "$nm root folders" "none accessible"
  h=$(on "$hostnode" "curl -s -m 10 -H 'X-Api-Key: $k' http://$addr/api/v3/health | grep -c '\"type\":\"error\"'")
  [ "${h:-0}" -eq 0 ] && ok "$nm health" "no errors" || bad "$nm health" "$h error-level issues"
done
# Bazarr (222), by its API (PET-854). A web root that answers says nothing about whether
# Bazarr synced the library: a failed sync leaves it up with empty series and movie lists
# (PET-852 hit exactly that). So read the key from its own config, ask /api/system/health,
# and report how many series and movies it lists. An unreadable key, a dead API, an empty
# list or a health issue all fail, and none of them skips.
bz_node=$(node_for 222)
if [ -z "$bz_node" ]; then bad "bazarr" "guest 222 not found on any node"; else
  # The key sits in the auth: block of config.yaml. Other blocks carry apikey: lines too
  # (sonarr, radarr), so take only the one under auth:.
  bz_key=$(pct_on "$bz_node" 222 "cat /var/lib/bazarr/config/config.yaml" \
    | awk '/^[a-z_]+:/ {sec=$1} sec=="auth:" && $1=="apikey:" {print $2; exit}' | tr -d "'\"")
  if [ -z "$bz_key" ]; then bad "bazarr api key" "not readable from /var/lib/bazarr/config/config.yaml"; else
    bz() {  # path -> body
      on "$bz_node" "curl -s -m 10 -H 'X-API-KEY: $bz_key' 'http://192.168.50.222:6767$1'"
    }
    bz_total() {  # path -> total, or empty when the body carries none
      bz "$1" | grep -o '"total": *[0-9]*' | head -1 | grep -o '[0-9]*$'
    }
    bz_health=$(bz /api/system/health)
    if ! grep -q '"data"' <<< "$bz_health"; then
      bad "bazarr api" "/api/system/health gave no data"
    else
      bz_issues=$(grep -o '"object"' <<< "$bz_health" | wc -l | tr -d ' ')
      [ "${bz_issues:-0}" -eq 0 ] && ok "bazarr health" "no issues reported" \
        || bad "bazarr health" "$bz_issues issue(s) reported by /api/system/health"
    fi
    bz_series=$(bz_total "/api/series?start=0&length=1")
    bz_movies=$(bz_total "/api/movies?start=0&length=1")
    if [ -z "$bz_series" ] || [ -z "$bz_movies" ]; then
      bad "bazarr library" "series='${bz_series:-none}' movies='${bz_movies:-none}' -- the API gave no total"
    elif [ "$bz_series" -eq 0 ] || [ "$bz_movies" -eq 0 ]; then
      bad "bazarr library" "lists $bz_series series and $bz_movies movies -- a sync with Sonarr or Radarr failed"
    else
      ok "bazarr library" "lists $bz_series series and $bz_movies movies"
    fi
  fi
fi
# The library itself, per guest, at whatever path that guest actually mounts it.
#
# WHY THIS EXISTS. sonarr/radarr/prowlarr moved to pve03 on 2026-09-04 and pve03
# has NO ZFS -- `media` and `downloads` are pve02's pools reached over NFS. The
# library became a network dependency for the apps that import into it, and
# nothing here noticed. PET-322 exists because these mounts do go missing.
#
# A failed mount leaves an EMPTY DIRECTORY behind, which reads as a library with
# nothing in it rather than as an error. So: mounted, then non-empty, then
# actually written to.
#
# ⚠ NEVER HARDCODE THE IN-CONTAINER PATH. It differs per guest, and assuming it
# is how this check first went wrong (PET-333):
#     104 sonarr    /mnt/media   /downloads
#     109 prowlarr  /media       /downloads
#     236 plex-home  /mnt/media   /mnt/downloads (ro)
# In 104, `/mnt/downloads` is a stray empty directory on the 4 G rootfs -- writable,
# and nothing to do with the pool. A check that touched it would pass while proving
# the opposite of what it claims. The path is read from `pct config`'s mp= field.
#
# ⚠ AND TEST FROM INSIDE THE CONTAINER, never from the host account. The paths are
# owned by the unprivileged-LXC mapped ids with no o+w (media 100000:100999,
# downloads 101000:100000), so an operator's own uid is CORRECTLY refused.
#
# The group assertion is `file inherits directory`, not a literal: media and
# downloads have different groups, so either constant would be wrong for the other.
pct_config() {  # node, vmid
  if [ "$1" = "$PVE03" ]; then on "$1" "sudo /usr/sbin/pct config $2"
  else on "$1" "pct config $2"; fi
}
# plex-remote 244 must hold the Iris Xe, which /dev/dri/by-path names by PCI address. Its
# renderD number moves with the DRM drivers pve03 loads (PET-1067), and a stale dev0 either
# blocks the start or hands Plex the RTX 3050. To move dev0, re-run
# configure-lxc-passthrough.yml with -e lxc_passthrough_allow_restart=true.
IRIS=$(on $PVE03 "readlink -f /dev/dri/by-path/pci-0000:00:02.0-render")
# --current reads what the running container holds. Plain `pct config` adds pending changes, so a
# corrected dev0 that has not restarted the container would pass.
DEV0=$(on $PVE03 "sudo /usr/sbin/pct config 244 --current" | sed -n 's/^dev0: \([^,]*\).*/\1/p')
DEV0_PENDING=$(pct_config $PVE03 244 | sed -n 's/^dev0: \([^,]*\).*/\1/p')
# CT 244 always has a dev0 line, so an empty value of any of the three means a read failed.
if [ -z "$IRIS" ] || [ -z "$DEV0" ] || [ -z "$DEV0_PENDING" ]; then
  bad "plex-remote render node" "could not read pve03 (Iris Xe '${IRIS:-?}', running dev0 '${DEV0:-?}', pending dev0 '${DEV0_PENDING:-?}')"
elif [ "$IRIS" != "$DEV0" ]; then
  bad "plex-remote render node" "dev0 is $DEV0 but the Iris Xe is $IRIS; re-run configure-lxc-passthrough.yml with lxc_passthrough_allow_restart=true"
elif [ "$DEV0_PENDING" != "$DEV0" ]; then
  bad "plex-remote render node" "running dev0 is the Iris Xe ($DEV0) but a pending change sets $DEV0_PENDING; re-run configure-lxc-passthrough.yml before any restart of CT 244"
else
  ok "plex-remote render node" "dev0 $DEV0 is the Iris Xe, with no pending change"
fi

for e in "104|sonarr" "105|radarr" "109|prowlarr" "110|qbittorrent" "236|plex-home"; do
  IFS='|' read -r id nm <<< "$e"
  hostnode=$(node_for "$id")
  [ -z "$hostnode" ] && { bad "$nm library" "guest not found on any node"; continue; }
  cfg=$(pct_config "$hostnode" "$id" | grep -E '^mp[0-9]+:')
  [ -z "$cfg" ] && { skip "$nm library" "declares no mount points"; continue; }
  while IFS= read -r line; do
    [ -z "$line" ] && continue
    d=$(sed -n 's/.*,mp=\([^,]*\).*/\1/p' <<< "$line")
    [ -z "$d" ] && continue
    ro=0; grep -q ',ro=1' <<< "$line" && ro=1
    label="$nm $d"
    if ! pct_on "$hostnode" "$id" "mountpoint -q $d"; then
      bad "$label" "not mounted -- the app sees an empty directory"; continue
    fi
    n=$(pct_on "$hostnode" "$id" "ls -A $d" | wc -l | tr -d ' ')
    if [ "${n:-0}" -eq 0 ]; then
      bad "$label" "mounted but EMPTY -- export gone, or mounted over"; continue
    fi
    read -r fg dg <<< "$(pct_on "$hostnode" "$id" \
      "sh -c 'T=$d/.lab-verify.\$\$; touch \$T 2>/dev/null || exit 1; stat -c %g \$T; stat -c %g $d; rm -f \$T'" | tr '\n' ' ')"
    if [ "$ro" = "1" ]; then
      # Declared ro=1. Writable here would mean the flag is not in force.
      [ -z "$fg" ] && ok "$label" "$n entries, read-only as declared, on $hostnode" \
                   || bad "$label" "declared ro=1 but IS WRITABLE"
    elif [ -z "$fg" ]; then
      bad "$label" "$n entries, NOT writable -- imports will fail"
    elif [ "$fg" != "$dg" ]; then
      bad "$label" "writable but setgid lost (file $fg, dir $dg) -- other apps will not read it"
    else
      ok "$label" "$n entries, writable, setgid ($fg) on $hostnode"
    fi
  done <<< "$cfg"
done

# CAN THE APPS ACTUALLY IMPORT? Read access is not enough.
#
# An import is a MOVE, and a move needs write permission on the CONTAINING
# DIRECTORY, not on the file. qBittorrent creates each release directory; if it
# does so without group-write, Radarr and Sonarr can read the file, write the
# destination, and still fail to unlink the source:
#
#   System.UnauthorizedAccessException: Access to the path '...mkv' is denied
#   ---> System.IO.IOException: Permission denied
#        at DiskTransferService.TryMoveFileVerified(...)
#
# That is not hypothetical — it silently broke every automatic import until
# 2026-09-05 (PET-336). The cause was a missing UMASK on the qbittorrent
# container, so it built directories `drwxr-sr-x`. Nothing here noticed, because
# the mount was present, non-empty and writable AT ITS ROOT — which is what the
# checks above test. The failure lives one level down.
#
# So probe a real release directory, and probe it with the thing that has to do
# the unlinking.
sec "Imports can actually land"
for e in "104|sonarr" "105|radarr"; do
  IFS='|' read -r id nm <<< "$e"
  hostnode=$(node_for "$id")
  [ -z "$hostnode" ] && { bad "$nm import perms" "guest not found on any node"; continue; }
  dlroot=$(pct_config "$hostnode" "$id" | grep -E '^mp[0-9]+:' | grep -i downloads \
           | sed -n 's/.*,mp=\([^,]*\).*/\1/p' | head -1)
  [ -z "$dlroot" ] && { skip "$nm import perms" "declares no downloads mount"; continue; }
  rel=$(pct_on "$hostnode" "$id" "sh -c 'find $dlroot/completed -mindepth 1 -maxdepth 1 -type d | head -1'")
  if [ -z "$rel" ]; then
    skip "$nm import perms" "no completed releases to probe"; continue
  fi
  out=$(pct_on "$hostnode" "$id" \
    "sh -c 'T=\"$rel/.lab-verify.\$\$\"; touch \"\$T\" 2>/dev/null || { echo NOCREATE; exit 0; }; rm -f \"\$T\" 2>/dev/null && echo OK || echo NOUNLINK'")
  case "$out" in
    OK)       ok "$nm can import" "create+unlink inside a release dir on $hostnode";;
    NOCREATE) bad "$nm CANNOT import" "no write in $(basename "$rel") — qbit UMASK missing? every move will fail";;
    NOUNLINK) bad "$nm CANNOT import" "can create but not unlink in $(basename "$rel") — moves will fail";;
    *)        bad "$nm import perms" "probe returned '${out:-nothing}'";;
  esac
done

# The kill switch is only real if qbit has no network of its own.
QBNODE=$(node_for 110)
NS=$(pct_on "${QBNODE:-$PVE02}" 110 "docker inspect qbittorrent --format '{{.HostConfig.NetworkMode}}'" 2>/dev/null)
case "$NS" in container:*) ok "qbit inside gluetun netns" "no path out if the tunnel drops";; *) bad "qbit netns" "got '${NS:-unknown}' — traffic may bypass the VPN";; esac
VPN=$(pct_on "${QBNODE:-$PVE02}" 110 "docker exec gluetun wget -q -O - -T 10 https://api.ipify.org" 2>/dev/null)
WAN=$(curl -s -m 10 https://api.ipify.org 2>/dev/null)
if [ -n "$VPN" ] && [ -n "$WAN" ]; then
  [ "$VPN" != "$WAN" ] && ok "vpn exit differs from wan" "$VPN" || bad "VPN LEAK" "torrent traffic leaves on your own address"
else skip "vpn exit check" "could not read one of the addresses"; fi

sec "Monitoring tells the truth"
# scripts/lab-action.sh sets LAB_ACTION=1 on runner 232, which holds no key for the Pi (PET-861).
# Say so as a skip, so a run from there stays green when everything it can read is healthy.
if [ "${LAB_ACTION:-0}" = 1 ]; then
  skip "monitoring on the Pi" "lab-action has no certificate for pi1; run from the Mac to read it"
else
UP=$(on $PI 'sudo docker exec uptime-kuma sqlite3 /app/data/kuma.db "select count(*) from monitor where active=1"')
[ "${UP:-0}" -ge 15 ] && ok "monitors active" "$UP" || bad "monitors active" "only ${UP:-0}"
# A monitor named for a host that no longer exists is worse than no monitor.
# The name pve01 came back on 2026-10-23 for the node at .12 (PET-528). A pve01 monitor
# aimed at .12 is the new node; one aimed anywhere else is the dead R620's.
STALE=$(on $PI 'sudo docker exec uptime-kuma sqlite3 /app/data/kuma.db "select count(*) from monitor where active=1 and ((name like \"%pve01%\" and ifnull(hostname,0) != \"192.168.50.12\" and ifnull(url,0) not like \"%//192.168.50.12:%\") or url like \"%86.140%\" or url like \"%50.111%\")"')
[ "${STALE:-0}" -eq 0 ] && ok "no monitors for dead hosts" || bad "stale monitors" "$STALE point at hosts that are gone"
# ⚠ A TIMER'S STATE SAYS IT FIRED, NOT THAT IT WORKED. kuma-backup.timer reported success
# four times a day for nineteen days while the script wrote nothing: its guard refused the
# missing export and exited 0 (PET-386). Read what the last run said, not whether it ran.
# The script prints its `ok` line only after the integrity and emptiness checks pass, and
# it may print `pruned` lines after it, so look for the `ok` line rather than the last line.
LASTBK=$(on $PI 'sudo journalctl -o cat --no-pager _SYSTEMD_INVOCATION_ID=$(systemctl show -p InvocationID --value kuma-backup.service) 2>/dev/null')
BKOK=$(printf '%s\n' "$LASTBK" | grep -m1 '^ok ' || true)
if [ -n "$BKOK" ]; then ok "kuma backup wrote" "${BKOK#ok }"
elif [ -z "$LASTBK" ]; then bad "kuma backup" "no run recorded on the Pi"
else bad "kuma backup" "$(printf '%s\n' "$LASTBK" | tail -1)"; fi
fi

# ⚠ A STORE CAN BE ACTIVE WITH NOTHING MOUNTED ON IT. From 2026-09-14 to 2026-09-28 pve02's
# share was unmounted, vzdump wrote every archive to the root disk until it filled, and three
# guests stayed locked. Proxmox reported the store active throughout (PET-529). Each node runs
# backup-health at 06:00, which checks the mount, root use, archive age and locks, and pushes
# to Kuma. Read that run's verdict line, then check the mount live, since a verdict is a day old.
sec "Backups land off-node"
for n in $PVE02 $PVE03; do
  if [ "$n" = "$PVE03" ]; then SUDO=sudo; else SUDO=; fi
  # Read the journal by unit, then only the newest run: the lines from the last "Starting" on.
  # A run that hangs and is killed prints no verdict, and an older pass must not stand in for
  # it. The run passes only with an "ok" verdict and systemd's "Finished" line. An earlier
  # version read the run by InvocationID, which is empty once the oneshot has finished, so it
  # reported "no run recorded" over a passing run (PET-528, Plane comment c9a8da28).
  HV=$(on "$n" "$SUDO journalctl -q -u backup-health.service --since -36h -o cat --no-pager 2>/dev/null" \
    | awk '/^Starting backup-health\.service/ { run = "" } { run = run $0 "\n" } END { printf "%s", run }')
  HVLINE=$(printf '%b' "$HV" | grep -E '^(ok|FAIL) backup-health' | tail -1 || true)
  if [ -z "$HV" ]; then
    bad "backup-health $n" "no run in the last 36 h; is backup-health.timer installed?"
  else
    case "$HVLINE" in
      "FAIL backup-health"*) bad "backup-health $n" "${HVLINE#FAIL backup-health: }" ;;
      "ok backup-health"*)
        if printf '%b' "$HV" | grep -q '^Finished backup-health\.service'; then ok "backup-health $n" "last run passed"
        else bad "backup-health $n" "newest run did not finish cleanly; last: $(printf '%b' "$HV" | grep -v '^$' | tail -1)"; fi ;;
      *) bad "backup-health $n" "newest run printed no verdict; last: $(printf '%b' "$HV" | grep -v '^$' | tail -1)" ;;
    esac
  fi
  FS=$(on "$n" "findmnt -no FSTYPE --mountpoint /mnt/ollama-backups")
  case "$FS" in
    nfs*) ok "backup share mounted on $n" "$FS" ;;
    *)    bad "backup share mounted on $n" "got '${FS:-nothing}'; vzdump would write to the root disk" ;;
  esac
  RP=$(on "$n" "df --output=pcent / | tail -1" | tr -dc '0-9')
  if [ -z "$RP" ]; then bad "root disk on $n" "could not read df"
  elif [ "$RP" -lt 85 ]; then ok "root disk on $n" "${RP}% used"
  else bad "root disk on $n" "${RP}% used, limit 85%"; fi
done

# ⚠ CHECK EVERY RUNNER, AND CHECK THE SPREAD.
#
# This loop read `runner-233 pete-pi-1` until 2026-09-04 and never mentioned
# runner-232. So runner-232 sat as an EMPTY CONTAINER for seven weeks — created,
# running, registered with the org, reporting offline, with no runner software in
# /opt at all — while this suite reported the estate fully green (PET-335).
#
# An unchecked runner is not a spare. It is a machine everyone believes is a spare.
#
# The spread matters as much as the count: one runner per host. Both x64 runners
# briefly shared pve03, which would have made losing that node lose ALL x64 CI —
# and pve03 also holds Vault and the Terraform state, so the repair path would have
# gone down with the thing needing repair. `Placement matches intent` above pins
# which node each guest is on; this pins that they are not the same one.
#
# ⚠ A REFUSED READ IS NOT A DEAD RUNNER (PET-500). Listing the org's runners needs the
# admin:org scope, and a gh token without it gets HTTP 403. This loop used to discard
# stderr and print "not registered" for every runner on that path: three healthy hosts
# reported dead, and the one real fault, the token, hidden. So read the org once and say
# when it refused, then fall back to each runner's unit on its host, labelled as the host
# view. An active unit is not proof of registration, so the fallback skips rather than
# passes, and an inactive unit fails whichever view produced it.
sec "Runners"
on_root() { ssh -n -o ConnectTimeout=8 -o BatchMode=yes -i "$HOME/.ssh/id_ed25519_ansible" "root@$1" "$2" 2>/dev/null; }
# From lab-action (PET-861), the job token can't list the org's runners and 232 holds no root key
# for the runner hosts, so both views are unreadable there. Placement below still reads the nodes.
if [ "${LAB_ACTION:-0}" = 1 ]; then
  skip "runner registration" "lab-action can't read the org's runners or the runner hosts; run from the Mac"
else
RUNNERS_ERR=$(mktemp)
RUNNERS_JSON=$(gh api orgs/PeteDio-Labs/actions/runners 2>"$RUNNERS_ERR") || RUNNERS_JSON=""
if [ -z "$RUNNERS_JSON" ]; then
  bad "org runners API" "refused ($(grep -m1 -oE 'HTTP [0-9]+' "$RUNNERS_ERR" || echo 'no answer')); the token needs admin:org: gh auth refresh -h github.com -s admin:org"
fi
rm -f "$RUNNERS_ERR"
# PET-889: runner-232 is registered with petedio-iac alone, so the org list does not hold it.
if [ -n "$RUNNERS_JSON" ]; then
  REPO_JSON=$(gh api repos/PeteDio-Labs/petedio-iac/actions/runners 2>/dev/null) || REPO_JSON=""
  if [ -z "$REPO_JSON" ]; then bad "repo runners API" "unread; runner-232 is listed there"; fi
  # Two arguments, not one stream: each answer is a JSON document of several lines.
  RUNNERS_JSON=$(python3 -c '
import sys,json
a,b=[json.loads(x or "{}") for x in sys.argv[1:3]]
print(json.dumps({"runners": a.get("runners",[])+b.get("runners",[])}))' "$RUNNERS_JSON" "$REPO_JSON")
fi
for r in runner-220 runner-232 runner-233 pete-pi-1; do
  if [ -n "$RUNNERS_JSON" ]; then
    s=$(printf '%s' "$RUNNERS_JSON" | python3 -c "
import sys,json
for x in json.load(sys.stdin).get('runners',[]):
    if x['name']=='$r': print(x['status'])" 2>/dev/null)
    [ "$s" = "online" ] && ok "$r" "online" || bad "$r" "${s:-not registered}"
    continue
  fi
  unit="actions.runner.PeteDio-Labs.$r.service"
  if [ "$r" = runner-232 ] || [ "$r" = runner-220 ]; then unit="actions.runner.PeteDio-Labs-petedio-iac.$r.service"; fi
  case $r in
    runner-220) u=$(on_root 192.168.50.220 "systemctl is-active $unit") ;;
    runner-232) u=$(on_root 192.168.50.232 "systemctl is-active $unit") ;;
    runner-233) u=$(on_root 192.168.50.233 "systemctl is-active $unit") ;;
    pete-pi-1)  u=$(on $PI "systemctl is-active $unit") ;;
  esac
  if [ "$u" = "active" ]; then skip "$r" "unit active on the host; GitHub's view unread"
  else bad "$r" "unit ${u:-unread} on the host"; fi
done
fi
R232=$(node_for 232); R233=$(node_for 233)
if [ -z "$R232" ] || [ -z "$R233" ]; then
  bad "runners spread across nodes" "could not locate 232 (${R232:-?}) or 233 (${R233:-?})"
elif [ "$R232" = "$R233" ]; then
  bad "runners spread across nodes" "232 and 233 are BOTH on $R232 — one node outage kills all x64 CI"
else
  ok "runners spread across nodes" "232 on $R232, 233 on $R233, plus pete-pi-1"
fi

# ⚠ AN ONLINE RUNNER IS NOT A WORKING RUNNER, AND THIS SUITE HAS NOW LEARNED THAT TWICE.
#
# PET-335: runner-232 was registered with the org and reporting for seven weeks with no
# runner software in /opt at all. PET-364: it was registered, online, accepting jobs, with
# Docker installed and running — and could not pull a single image, because its rebuild
# dropped `features: nesting=1,keyctl=1` and an unprivileged LXC cannot mount overlayfs
# without them. Every containerised job that landed on it failed with
# `mount source: "overlay" ... permission denied`.
#
# ⚠ NOTHING ELSE CATCHES THIS. Terraform keeps `features` in ignore_changes on purpose
# (Proxmox rejects the mutation for API tokens), so the plan is clean either way and
# always will be. services/configure-runner-docker.yml asserted the flags in a COMMENT. The org
# runner API says "online". Four green signals over a runner that could not build.
#
# So the check is `run a container`, not `grep the config for nesting`. Configuration is
# what someone intended; this is what the machine can do. The image is tiny and the run
# exercises the exact overlayfs path that broke — the extract on pull, and the rootfs
# mount on start.
#
# Both runners, not just the one that broke: they carry the same runs-on label, so a job
# lands on either at random and a single bad runner makes CI a coin flip rather than an
# outage. That is harder to notice, not easier.
for v in 220 232 233; do
  # From lab-action (PET-861) this probe would pull and run an image with no approval, so skip it.
  if [ "${LAB_ACTION:-0}" = 1 ]; then
    skip "runner-$v can run containers" "lab-action runs no container; run from the Mac"
    continue
  fi
  n=$(node_for "$v")
  if [ -z "$n" ]; then
    bad "runner-$v can run containers" "guest not found on either node"
    continue
  fi
  H=$(pct_on "$n" "$v" "docker run --rm hello-world" | grep -c "Hello from Docker" 2>/dev/null)
  if [ "${H:-0}" -ge 1 ]; then
    ok "runner-$v can run containers" "docker ok on $n"
  else
    F=$(pct_on "$n" "$v" "cat /proc/self/status" | awk "/^CapEff/{print \$2}")
    bad "runner-$v can run containers" "docker cannot mount overlayfs on $n — check 'features: nesting=1,keyctl=1' (pct config $v); fix with scripts/lxc-features-$v.sh [CapEff ${F:-?}]"
  fi
done
# ⚠ A LIVE INFERENCE HOST IS NOT A HOST SERVING THE MODELS IT DECLARES.
#
# Both ollama instances on .12 answer, and both report nine models, so every
# liveness check passes. Neither model host_vars declares for the quality and fast
# lanes has been pulled (PET-369): `ollama_resident_models` pins qwen3.5:9b and
# qwen3.5:4b with keep_alive=-1, and the host has neither. The layout the host_vars
# header describes is not the layout .12 serves, so anything written against those
# names fails or falls back to whatever else is resident.
#
# Read the model names from host_vars, never from a list in this file. The
# 2026-07-21 retune replaced every model name on this host, and a copy here would
# have gone on reporting green against the retired set — the way the runner loop
# above reported green while never mentioning runner-232.
#
# This check needs no SSH. The Ollama API answers over the LAN, so drift on .12
# stays visible even from a workstation with no key for that host.
sec "Inference host serves what it declares"
if ! command -v ansible-inventory >/dev/null 2>&1; then
  skip "ollama declared set" "ansible-inventory not on PATH"
else
  OLLAMA_OUT=$(cd "$(dirname "$0")/../ansible" && python3 - <<'PY'
import json, re, subprocess, sys, urllib.request

try:
    hv = json.loads(subprocess.run(["ansible-inventory", "--host", "ollama-246"],
                                   capture_output=True, text=True, timeout=60).stdout)
except Exception as e:
    print(f"BAD\tollama declared set readable\t{type(e).__name__}")
    sys.exit(0)

def resolve(v, depth=0):
    """host_vars states models as {{ ollama_coder_model }}; expand against the same vars."""
    m = re.fullmatch(r"\s*\{\{\s*(\w+)\s*\}\}\s*", v) if isinstance(v, str) and depth < 5 else None
    return resolve(hv.get(m.group(1), v), depth + 1) if m else v

host = hv.get("ansible_host")
primary = hv.get("ollama_port") or 11434   # role default; host_vars does not restate it
declared = [resolve(m) for m in hv.get("ollama_base_models", [])]
resident = [(resolve(e.get("model")), e.get("port", primary))
            for e in hv.get("ollama_resident_models", [])]
ports = {primary} | {i.get("port") for i in hv.get("ollama_extra_instances", [])}

# ⚠ THIS CHECK READS ITS EXPECTATIONS FROM host_vars, SO host_vars GOING MISSING MUST BE A
# FAILURE (PET-419). It did not used to be. `hv.get(key, [])` yields [] for a renamed host,
# a moved inventory or a renamed variable, and an empty `declared` made `missing` empty too,
# so the check printed:
#
#     OK   declared models pulled   all 0 present
#
# A pass, carrying a count, that examined nothing. That is the PET-298/317/360/363/372/374
# shape wearing this repo's own house style — the count is real, it is just counting the
# empty list it was handed. The resident loop was worse: zero entries emitted zero lines, so
# a whole category of check vanished in silence rather than reporting anything at all.
#
# Reading expectations from a file was the right call and is not what is being reverted
# here: hardcoding the model names in this script is how a second declared model goes
# unchecked forever. The cost of reading them is that their absence has to be loud.
if not host:
    print("BAD\tollama inventory readable\tansible-inventory returned no ansible_host — host renamed or inventory moved")
    sys.exit(0)
if not declared:
    print("BAD\tollama base models declared\thost_vars has no ollama_base_models — renamed, or the host is not the ollama host")
if not resident:
    print("SKIP\tollama resident models declared\thost_vars declares none; nothing to keep warm")

served = {}
for p in sorted(ports):
    try:
        d = json.loads(urllib.request.urlopen(f"http://{host}:{p}/api/tags", timeout=10).read())
        served[p] = {m["name"] for m in d.get("models", [])}
        print(f"OK\tollama :{p} answers\t{len(served[p])} models")
    except Exception as e:
        served[p] = set()
        print(f"BAD\tollama :{p} answers\t{type(e).__name__}")

# `declared` is non-empty by the guard above, so "all N present" can no longer mean N=0.
if served.get(primary) and declared:
    missing = [m for m in declared if m not in served[primary]]
    print(f"BAD\tdeclared models pulled\tMISSING {', '.join(missing)}" if missing
          else f"OK\tdeclared models pulled\tall {len(declared)} of {len(declared)} declared present")

for model, port in resident:
    if served.get(port):
        here = model in served[port]
        print(f"{'OK' if here else 'BAD'}\tresident {model} on :{port}\t"
              f"{'' if here else 'declared keep_alive=-1, never pulled'}")

# ⚠ A MODEL THAT LEAVES ollama_resident_models STAYS LOADED (PET-525). Every instance runs
# with OLLAMA_KEEP_ALIVE=-1, so dropping qwen3:8b from the list freed no VRAM by itself.
# /api/ps lists what an instance holds loaded; anything there that host_vars does not
# declare resident on that port is drift. The ollama-models role unloads it.
want = {(m, p) for m, p in resident}
for p in sorted(ports):
    try:
        d = json.loads(urllib.request.urlopen(f"http://{host}:{p}/api/ps", timeout=10).read())
    except Exception as e:
        print(f"BAD\tollama :{p} loaded set readable\t{type(e).__name__}")
        continue
    extra = sorted(m["name"] for m in d.get("models", []) if (m["name"], p) not in want)
    print(f"BAD\tollama :{p} holds only declared models\tundeclared {', '.join(extra)}; run playbooks/ollama/ollama-models.yml"
          if extra else f"OK\tollama :{p} holds only declared models\t{len(d.get('models', []))} loaded")
    # ⚠ A LOADED MODEL IS NOT A MODEL ON THE GPU (PET-762). For two weeks both lanes served
    # from the CPU at 7 tok/s, because the driver's userspace and kernel module had drifted
    # apart, and every check above stayed green: the API answered and the right models were
    # loaded. /api/ps reports size_vram beside size, so compare them for every model loaded.
    loaded = d.get("models", [])
    if not loaded:
        print(f"SKIP\tollama :{p} models fully on GPU\tnothing loaded, so no placement to read")
    for m in loaded:
        size, vram = m.get("size") or 0, m.get("size_vram") or 0
        print(f"OK\tollama :{p} {m['name']} on GPU\t{vram} of {size} bytes in VRAM" if size and vram >= size
              else f"BAD\tollama :{p} {m['name']} on GPU\tonly {vram} of {size} bytes in VRAM; check nvidia-smi on ollama-246 and pve01")
PY
)
  # ⚠ THREE VERDICTS, NOT TWO. This used to be `OK -> ok, everything else -> bad`, which
  # silently turned any new verdict into a failure — so emitting SKIP from the python above
  # would have made a legitimately-empty declaration report red. An `else` that means
  # "failure" is fine while there are two cases and a trap the moment there are three.
  # `*)` is `bad` on purpose: an unrecognised verdict is this script disagreeing with itself,
  # which is a fault and not a pass.
  while IFS=$'\t' read -r verdict name detail; do
    [ -z "$verdict" ] && continue
    case "$verdict" in
      OK)   ok   "$name" "$detail" ;;
      SKIP) skip "$name" "$detail" ;;
      BAD)  bad  "$name" "$detail" ;;
      *)    bad  "$name" "unrecognised verdict '$verdict' — $detail" ;;
    esac
  done <<< "$OLLAMA_OUT"
fi

sec "Claude Code host"
# 247 runs `claude remote-control`, so a session on it is drivable from a phone. Placement
# is already asserted above (everything not in INTENT_PVE02 must be on pve03); what this
# section asks is whether the thing the host exists for actually works.
CNODE=$(node_for 247)
if [ -z "$CNODE" ]; then
  bad "claude-247 exists" "on neither node — claude.tf declares it"
else
  # A file on disk is not a runnable toolchain. Run the binary, as the user that owns it.
  # ABSOLUTE PATH ON PURPOSE: `su - claude -c ...` is non-interactive, Debian's .bashrc
  # returns early for that, and the PATH line the role appends never runs — so a PATH-based
  # check would report a broken host that is fine. The unit sets PATH explicitly for the
  # same reason; this mirrors what the unit does.
  CV=$(pct_on "$CNODE" 247 "su - claude -c '/home/claude/.npm-global/bin/claude --version'" | tr -d '\r' | head -1)
  [ -n "$CV" ] && ok "claude code runs" "$CV" || bad "claude code runs" "no version from the claude user"

  # ⚠ ENUMERATE THE UNITS, NEVER NAME ONE. claude_remote_sessions in the role's defaults
  # decides which units exist. A check hardcoding `claude-remote-iac` would go on reporting
  # green while a second declared project was never looked at -- the same trap the Ollama
  # section below refuses by reading its model names from host_vars instead of this file.
  CUNITS=$(pct_on "$CNODE" 247 "sh -c 'ls -1 /etc/systemd/system/claude-remote-*.service 2>/dev/null'" | tr -d '\r' | xargs -r -n1 basename)
  if [ -z "$CUNITS" ]; then
    # The units land STOPPED and stay that way until an operator has signed in with /login --
    # a step no play can do (Remote Control refuses API keys and setup-token tokens). So NO
    # unit at all is "bootstrap unfinished", not drift, and skips rather than fails.
    skip "remote-control server" "no units on the host — ansible/roles/claude-code/README.md"
  else
    for U in $CUNITS; do
      ST=$(pct_on "$CNODE" 247 "systemctl is-active ${U%.service}" | tr -d '\r')
      if [ "$ST" != "active" ]; then
        # ⚠ NAME A CLAUDE STARTED BY HAND (PET-431). From 2026-09-12 to 2026-09-14 this unit was
        # down while a `claude` started from an SSH login served Remote Control. Failing was
        # right -- that process died with its login -- but "is-active: inactive" contradicted
        # the screen of the person using it, and two diagnoses went wrong from there.
        # Match both names: the `claude` launcher execs `claude.exe`, which holds the sockets.
        STRAY=$(pct_on "$CNODE" 247 "sh -c 'for p in \$(pgrep -u claude -x \"claude(\\.exe)?\"); do grep -qs user.slice /proc/\$p/cgroup && echo \$p; done'" | tr -d '\r' | xargs)
        if [ -n "$STRAY" ]; then
          bad "unit active: $U" "is-active: ${ST:-unknown}; a claude started by hand (pid $STRAY) runs outside systemd and dies with its login"
        else
          bad "unit active: $U" "is-active: ${ST:-unknown}"
        fi
        continue
      fi
      ok "unit active: $U"

      # ⚠ READ THIS START'S JOURNAL, NOT THE UNIT'S. `journalctl -u` returns every run the
      # journal still holds, so a marker from a run that ended hours ago would describe a
      # process that no longer exists. The invocation id names this run and no other.
      INV=$(pct_on "$CNODE" 247 "systemctl show -p InvocationID --value ${U%.service}" | tr -d '\r ')
      if [ -z "$INV" ]; then
        bad "serving: $U" "active, but systemd reports no InvocationID to read its journal by"
        continue
      fi

      # ⚠ THE "READY BANNER" THIS CHECK USED TO PASS ON WAS THE CONSENT PROMPT (PET-431).
      # In `claude remote-control`, 'The session keeps running on this machine' is printed
      # ONLY by the one-time consent dialog, right before the server blocks on
      # `Enable Remote Control? (y/n)` -- forever, under systemd, with stdin on /dev/null, while
      # `is-active` says active. So this check reported `serving` exactly when the server could
      # not serve, and a server past the prompt never prints that sentence at all.
      #
      # The prompt itself is invisible while the process lives. It ends without a newline, so
      # journald holds it until the stream closes and stamps it with the STOP time
      # (`_LINE_BREAK=eof`) -- which is how it was read as a shutdown message. Match the
      # dialog's first line instead, which is newline-terminated and lands at once.
      #
      # Only the FIRST lines of a start, because both markers print before the server does
      # anything else. After them a run only grows: a startup burst of status redraws (about
      # 670 lines in the first 2.5 minutes on 2026-09-14), then a line per reconnect.
      CONSENT='Take this session with you'
      LOGIN_ERR='must be logged in'
      MARK=$(pct_on "$CNODE" 247 "sh -c 'journalctl _SYSTEMD_INVOCATION_ID=$INV -o cat --no-pager 2>/dev/null | head -n 100 | grep -E \"$CONSENT|$LOGIN_ERR\" | tail -1'" | tr -d '\r')
      case "$MARK" in
        *"$CONSENT"*)
          bad "serving: $U" "waiting at the one-time 'Enable Remote Control? (y/n)' prompt — roles/claude-code/README.md, step 4"
          continue ;;
        *"$LOGIN_ERR"*)
          bad "serving: $U" "no eligible claude.ai login — run /login as the claude user"
          continue ;;
      esac

      # A server past the prompt holds a connection to the API, and that connection is the
      # feature working. ATTRIBUTE IT TO THIS UNIT'S OWN PROCESSES: a bare count of established
      # :443 is satisfied by apt, gh, npm or a claude started by hand. On 2026-09-12 PET-406
      # counted 26 of them in user.slice and none in this unit, and concluded the server holds
      # no connection. The server was at the prompt; the 26 were the hand-started claude doing
      # the serving. Read the pids from the unit's cgroup so a spawned session's socket counts.
      CPIDS=$(pct_on "$CNODE" 247 "sh -c 'cat /sys/fs/cgroup/system.slice/$U/cgroup.procs 2>/dev/null'" | tr -d '\r' | tr '\n' ' ')
      [ -z "$(echo "$CPIDS" | tr -d ' ')" ] && CPIDS=$(pct_on "$CNODE" 247 "systemctl show -p MainPID --value ${U%.service}" | tr -d '\r ')
      PIDRE=$(echo "$CPIDS" | tr ' ' '\n' | grep -E '^[0-9]+$' | grep -v '^0$' | paste -sd'|' -)
      if [ -z "$PIDRE" ]; then
        bad "serving: $U" "active but exposes no pid to check"
        continue
      fi

      # Distinguish "no connection" from "no ss": both would otherwise print 0 and blame the
      # server. Say what was examined, not only what was found.
      if ! pct_on "$CNODE" 247 "sh -c 'command -v ss >/dev/null 2>&1'"; then
        skip "serving: $U" "ss (iproute2) not installed — cannot attribute a connection"
        continue
      fi
      ES=$(pct_on "$CNODE" 247 "sh -c 'ss -tnpH state established dport = :443 2>/dev/null'" | tr -d '\r' | grep -cE "pid=(${PIDRE}),")
      if [ "${ES:-0}" -ge 1 ]; then
        ok "serving: $U" "$ES outbound HTTPS from this unit; no consent or login marker since it started"
      else
        bad "serving: $U" "past the prompt, but holds no :443 — journalctl _SYSTEMD_INVOCATION_ID=$INV"
      fi
    done
  fi

  # ── The retired work loop (PET-399, retired by PET-547) ──────────────────
  # The claude-code role removes the loop's units and its key directory. Check that they
  # are gone. The EXAMINED marker separates "read the host and found nothing" from "could
  # not read the host": without it, a failed pct exec prints nothing and reads as absent.
  LOOPLEFT=$(pct_on "$CNODE" 247 "sh -c 'ls -1d /etc/systemd/system/claude-loop.timer /etc/systemd/system/claude-loop.service /etc/claude-loop 2>/dev/null; echo EXAMINED'" | tr -d '\r')
  case "$LOOPLEFT" in
    *EXAMINED*)
      LOOPLEFT=$(printf '%s\n' "$LOOPLEFT" | grep -v '^EXAMINED$' | paste -sd' ' -)
      if [ -z "$LOOPLEFT" ]; then
        ok "retired work loop absent" "no claude-loop.{timer,service} and no /etc/claude-loop"
      else
        bad "retired work loop absent" "still on 247: $LOOPLEFT — run ansible-claude-247.yml"
      fi ;;
    *) bad "retired work loop absent" "could not read 247 through pct exec — examined nothing" ;;
  esac
fi

sec "Vault config matches what vault-config declares (PET-894)"
# scripts/lab-action.sh lists Vault's policy and role names while its token lives and sets
# LAB_VAULT_LIVE. Names only: a policy edited by hand under its declared name is not found here.
if [ -n "${LAB_VAULT_LIVE:-}" ] && [ -r "$LAB_VAULT_LIVE" ]; then
  DRIFT=$(python3 "$(dirname "$0")/vault-config-drift.py" "$LAB_VAULT_LIVE" 2>&1); DRC=$?
  DSUM=$(printf '%s\n' "$DRIFT" | tail -1)
  case "$DRC" in
    0) ok "vault names match vault-config" "$DSUM" ;;
    3) skip "vault names match vault-config" "Vault refused the list grant; apply the lab-action-read policy (PET-894)" ;;
    *) printf '%s\n' "$DRIFT" | head -5; bad "vault names match vault-config" "$DSUM" ;;
  esac
else
  skip "vault names match vault-config" "no live listing; run through lab-action.yml"
fi

printf "\n\033[1m%d passed, %d failed, %d skipped\033[0m\n" "$PASS" "$FAIL" "$SKIP"
[ "$FAIL" -eq 0 ] || exit 1
