#!/usr/bin/env bash
# observability-survey: read-only fact finding for log and metric gaps (PET-982).
#
# WHAT IT DOES. For every running guest, it asks the guest what runs there and where logs live, and
# it asks Loki which hosts, stacks and apps sent lines in the last 24 hours. It places nothing and
# changes nothing. It never reads a log file's contents: only names, sizes, modes and ages.
#
# RUN IT from the Mac or 247 (needs the Proxmox node key and a route to Loki):
#   scripts/observability-survey.sh > ~/mac-reports/observability-survey.txt
#   then paste the file into a "Host step result" comment on PET-982.
#
# The output has one section per guest and a Loki section last. Bash 3.2 compatible.
set -u

NODES="192.168.50.10 192.168.50.11 192.168.50.12"
LOKI="http://192.168.50.240:3100"
SSH_OPTS="-o ConnectTimeout=8 -o BatchMode=yes -o StrictHostKeyChecking=accept-new"
CAP=70

# Runs inside each guest with sh. Reads only.
read -r -d '' REMOTE <<'EOS'
echo "host: $(hostname)"
for u in alloy prometheus-node-exporter node-exporter promtail; do
  s=$(systemctl is-active "$u" 2>/dev/null || rc-service "$u" status 2>/dev/null | head -1)
  [ -n "$s" ] && echo "unit $u: $s"
done
echo "running services:"
systemctl list-units --type=service --state=running --no-legend 2>/dev/null | awk '{print "  " $1}' | grep -Ev 'systemd|dbus|getty|cron|rsyslog|ssh|networkd|resolved|udev|polkit|unattended|console' | head -25
if command -v docker >/dev/null 2>&1; then echo "docker containers:"; docker ps --format '  {{.Names}} ({{.Image}})' 2>/dev/null | head -15; fi
echo "log files touched in the last 2 days (path, size, mode, owner):"
find /var/log /var/lib /opt /srv -maxdepth 5 -type f \( -name '*.log' -o -name '*.txt' \) -mtime -2 2>/dev/null \
  | grep -Ei 'log' | grep -Ev '/(proc|cache|node_modules|\.git)/|journal|wtmp|lastlog|btmp|apt/|dpkg|alternatives|fontconfig' \
  | head -25 | while read -r f; do stat -c '  %n  %s bytes  %a  %U:%G' "$f" 2>/dev/null; done
EOS

echo "observability survey, $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "read-only: names, sizes, modes only; no log content"
echo

for node in $NODES; do
  list=$(ssh $SSH_OPTS "root@$node" 'pct list' 2>/dev/null) || { echo "node $node: not reachable"; continue; }
  echo "$list" | awk 'NR>1 && $2=="running" {print $1}' | while read -r id; do
    echo "=============== node $node, guest $id"
    printf '%s\n' "$REMOTE" | ssh $SSH_OPTS "root@$node" "pct exec $id -- sh -s" 2>&1 | head -$CAP
  done
done

echo
echo "=============== Loki, last 24 hours"
if ! curl -fsS -m 10 "$LOKI/ready" >/dev/null 2>&1; then echo "Loki at $LOKI did not answer: no Loki data read"; exit 0; fi
echo "label host:  $(curl -fsS -m 10 "$LOKI/loki/api/v1/label/host/values" | tr -d '\n' | cut -c1-600)"
echo "label stack: $(curl -fsS -m 10 "$LOKI/loki/api/v1/label/stack/values" | tr -d '\n' | cut -c1-300)"
echo "label app:   $(curl -fsS -m 10 "$LOKI/loki/api/v1/label/app/values" | tr -d '\n' | cut -c1-300)"
echo "lines per host and job (count_over_time 24h):"
curl -fsS -m 30 -G "$LOKI/loki/api/v1/query" --data-urlencode 'query=sum by (host, job) (count_over_time({job=~".+"}[24h]))' \
  | python3 -c 'import json,sys
d=json.load(sys.stdin)["data"]["result"]
for r in sorted(d, key=lambda r:(r["metric"].get("host",""), r["metric"].get("job",""))):
    print("  %-20s %-14s %s" % (r["metric"].get("host","?"), r["metric"].get("job","?"), r["value"][1]))
print("read %d host/job series" % len(d))'
