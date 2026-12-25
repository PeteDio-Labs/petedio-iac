#!/usr/bin/env bash
# lab-probe — run one read-only probe inside LXC 237 (pete-bot, lab-agent, tracerr) from the
# homelab runner (PET-878, PET-879; extends PET-861). A thread dispatches it through lab-action.yml
# instead of handing Pedro a prompt for the Mac.
#
#   scripts/lab-probe.sh journal <args>   # unit=lab-agent since=... until=... mode=callers|lines|count
#   scripts/lab-probe.sh mtrace   <args>   # title=<text>   -> tracerr trace_request, as caller lab-agent
#   scripts/lab-probe.sh media_ask <args> # question=<text> -> lab-agent POST /v1/media/ask
#   scripts/lab-probe.sh guests           # {"data":{"guests":[{vmid,node,status}]}} for scripts/check-staleness.py
#   scripts/lab-probe.sh vzdump_log node=pve02 [task=0|1|2]   # why a node's newest vzdump run left a guest out: task status and failure lines
#   scripts/lab-probe.sh capacity        # disk and memory percent for every node, storage and container (PET-1356)
#   scripts/lab-probe.sh backups         # each guest's newest backup: age, size, storage (PET-1356)
#   scripts/lab-probe.sh gpu             # each node's GPUs: use, memory, temperature (PET-1356)
#   scripts/lab-probe.sh failed_units    # failed systemd units on every node and running container (PET-1356)
#   scripts/lab-probe.sh unit_state vmid=246   # the fixed units of one guest: state, restarts, error-line count (PET-1356)
#   scripts/lab-probe.sh backup_jobs      # the cluster's vzdump jobs: id, schedule, storage, mode, enabled (PET-884)
#   scripts/lab-probe.sh node_tasks node=pve03 vmid=249 [limit=1..20]   # who started or stopped one guest: the node's task log entries for it, with type, user, token and status
#   scripts/lab-probe.sh guest_unit vmid=119|218   # one fixed unit in one fixed guest: state, port, journal tail (node-exporter on Authentik, sshd on decoy 218)
#   scripts/lab-probe.sh prometheus       # alert rules on metrics-240: metric-alerts rules, Prometheus rules, alerts, targets
#   scripts/lab-probe.sh vault_audit [hours=1..24]   # Vault audit lines in Loki on metrics-240: counts by caller, operation, path prefix and address, and the watch's findings
#   scripts/lab-probe.sh loki_hosts [hours=1..24]   # which hosts and apps pushed lines to Loki on metrics-240 in the window, with line counts (PET-982)
#   scripts/lab-probe.sh loki_top [hours=1..24] [host=<name>]   # where the log volume is: top host/unit/level series, or one host's most common line shapes
#   scripts/lab-probe.sh ollama_ps [port=11435|host=laptop]  # models loaded in Ollama on CT 246 (default :11434) or on the laptop PETE-AI: name, size, VRAM share, expiry, then the models pulled
#   scripts/lab-probe.sh schedule         # tracerr's scheduled search (MED-12): is it on, and what did its runs read and search
#   scripts/lab-probe.sh health [service=pete-bot|lab-agent|llm-gateway]   # GET /health on 237; all three when none is named
#   scripts/lab-probe.sh hippocampus   # GET /health on LXC 253 from 237 (CHG-0005): ok, journal and notes must all be true
#   scripts/lab-probe.sh warehouse   # the log warehouse on LXC 254 (CHG-0013): row counts, newest and oldest line, dead letters, one timed query, the tap's health
#   scripts/lab-probe.sh warehouse_errors   # a week of the warehouse by Eastern day: errors and warnings per host per hour, top units, and counts of fixed problem phrases. No line text
#   scripts/lab-probe.sh gateway [hours=1..72]   # llm-gateway on 237: unit state and its llm_call audit lines by caller, provider, result and error text (PET-964)
#
# WHAT RUNS. Each probe is a fixed command. The caller supplies values, never commands: every value
# must match a strict pattern below, and the remote text carries only base64 or an allowlisted
# word, so no value reaches a shell as code.
#
# CREDENTIALS. None is placed. The `mtrace` probe and `media_ask` read lab-agent's own tracerr token and ask
# port from /etc/lab-agent/lab-agent.env inside 237, as root, in one remote command. The token
# never leaves 237 and never reaches this script's output. The caller shows in tracerr's journal as
# `lab-agent`, which is the same caller the media assistant uses.
#
# WHAT IT PRINTS. The run log is public. `journal` prints counts and distinct `caller=` values by
# default; `lines` prints only lines matching a fixed phrase, cut to 300 characters. `tracerr` and
# `media_ask` print the reply, cut to 2000 characters, which names the titles in it. The last line
# is a summary that says what was examined, so an empty window reads as `0 lines`, never as a pass.
#
# Needs the SSH setup lab-action.sh builds: the `ssh` wrapper first on PATH, the node aliases, and
# the pinned host keys. Run it through lab-action.sh, not by hand.
set -euo pipefail

PROBE="${1:-}"
ARGS="${2:-}"

die() { echo "REFUSED: $*" >&2; exit 2; }

# key=value pairs, space separated. Values may hold spaces only for title and question.
declare -A KV=()
parse() {
  local s="$ARGS" key val
  while [ -n "$s" ]; do
    s="${s#"${s%%[![:space:]]*}"}"
    [ -n "$s" ] || break
    key="${s%%=*}"
    [[ "$s" == *=* && "$key" =~ ^[a-z]+$ ]] || die "args must be key=value pairs, got '${s:0:40}'"
    s="${s#*=}"
    if [[ "$key" == title || "$key" == question ]]; then
      val="$s"; s=""   # the text runs to the end, so put it last
    else
      val="${s%%[[:space:]]*}"; s="${s#"$val"}"
    fi
    KV[$key]="$val"
  done
}
parse
need() { [ -n "${KV[$1]:-}" ] || die "$PROBE needs $1=..."; }
only() { local k; for k in "${!KV[@]}"; do [[ " $* " == *" $k "* ]] || die "$PROBE takes no '$k'"; done; }

# guests needs no 237: it asks the first node that answers for the cluster's guest list and prints
# vmid, node and status only (no names, no addresses), as the vault staleness check reads it.
if [ "$PROBE" = guests ]; then
  [ -z "$ARGS" ] || die "guests takes no args"
  for n in 192.168.50.10 192.168.50.11 192.168.50.12; do
    if J="$(ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$n" 'pvesh get /cluster/resources --type vm --output-format json' 2>/dev/null)" && [ -n "$J" ]; then
      OUT="$(printf '%s' "$J" | python3 -c 'import json,sys; g=[{"vmid":r["vmid"],"node":r["node"],"status":r["status"]} for r in json.load(sys.stdin) if "vmid" in r]; print(json.dumps({"data":{"guests":g}}, separators=(",",":")))' 2>/dev/null)" || continue
      N="$(printf '%s' "$OUT" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["data"]["guests"]))')"
      [ "$N" -gt 0 ] || continue
      echo "$OUT"
      echo "probe guests: $N guests read from $n"
      exit 0
    fi
  done
  echo "FAILED: no node answered pvesh, so no guest was read." >&2; exit 1
fi

# vzdump_log reads why a node's last backup run left a guest out (MED backups-pve02, 2026-12-08). It asks the node that
# the caller names (node=pve01|pve02|pve03, nothing else) for its three newest vzdump tasks and prints, per task, the
# start time, status and exit code. For the newest task it prints only log lines that name a failure or a skip
# (ERROR, WARN, failed, skipping, unable, timeout, lock, each as a whole word), cut to 300 characters, at most 40, and the task's last
# line. Those lines are remote text, so they may carry a guest name ("Backup of VM 236 ... failed"), and this run
# log is public. The last line says how many tasks and
# log lines were read, so an empty answer reads as "0 lines", never as a pass.
if [ "$PROBE" = vzdump_log ]; then
  only node task
  TASK_IDX="${KV[task]:-0}"
  [[ "$TASK_IDX" =~ ^[0-2]$ ]] || die "task must be 0, 1 or 2 (0 is the newest)"
  NODE_NAME="${KV[node]:-pve02}"
  case "$NODE_NAME" in pve01) NIP=192.168.50.12 ;; pve02) NIP=192.168.50.11 ;; pve03) NIP=192.168.50.10 ;; *) die "node must be pve01, pve02 or pve03" ;; esac
  TASKS="$(ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$NIP" "pvesh get /nodes/$NODE_NAME/tasks --typefilter vzdump --limit 3 --output-format json" 2>/dev/null)" \
    && [ -n "$TASKS" ] || { echo "FAILED: $NODE_NAME did not answer for its vzdump tasks, so nothing was examined." >&2; exit 1; }
  printf '%s' "$TASKS" | python3 -c '
import json, sys, time
for x in json.load(sys.stdin):
    print("task start=%sZ status=%s" % (time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(x.get("starttime", 0))), x.get("status", "running")))
'
  UPID="$(printf '%s' "$TASKS" | python3 -c 'import json,sys; t=json.load(sys.stdin); i=int(sys.argv[1]); print(t[i]["upid"] if len(t) > i else "")' "$TASK_IDX")"
  NTASKS="$(printf '%s' "$TASKS" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')"
  [ -n "$UPID" ] || { echo "probe vzdump_log: read 0 vzdump tasks on $NODE_NAME, so no run was examined"; exit 1; }
  [[ "$UPID" =~ ^UPID:[A-Za-z0-9:@._-]+$ ]] || die "the task id from $NODE_NAME has an unexpected shape"
  LOG="$(ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$NIP" "pvesh get /nodes/$NODE_NAME/tasks/$UPID/log --limit 5000 --output-format json" 2>/dev/null)" \
    && [ -n "$LOG" ] || { echo "FAILED: $NODE_NAME did not answer for the newest task's log, so the run was not examined." >&2; exit 1; }
  printf '%s' "$LOG" | python3 -c '
import json, re, sys
lines = [x.get("t", "") for x in json.load(sys.stdin)]
pat = re.compile(r"\b(ERROR|WARN|WARNING|failed|skipping|unable|timeout|locked|lock)\b", re.I)
hits = [l[:300] for l in lines if pat.search(l)]
for l in hits[:40]:
    print("log: " + l)
print("last: " + (lines[-1][:300] if lines else "(empty log)"))
print("probe vzdump_log: read %d task(s) on %s, %d log line(s), %d matched a failure word" % (int(sys.argv[1]), sys.argv[2], len(lines), len(hits)))
' "$NTASKS" "$NODE_NAME"
  exit 0
fi

# backup_jobs asks the first node that answers for the cluster's vzdump jobs and prints, per job, the id,
# schedule, storage, mode, whether it is enabled, what it covers (a count of guests, or "all"), the node it
# is pinned to ("any" when none) and its excluded guests. It prints
# no comment text and no mail address. A cluster that holds 0 jobs is a valid answer and says so.
if [ "$PROBE" = backup_jobs ]; then
  [ -z "$ARGS" ] || die "backup_jobs takes no args"
  for n in 192.168.50.10 192.168.50.11 192.168.50.12; do
    if J="$(ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$n" 'pvesh get /cluster/backup --output-format json' 2>/dev/null)" && [ -n "$J" ]; then
      printf '%s' "$J" | python3 -c '
import json, sys
jobs = json.load(sys.stdin)
if not isinstance(jobs, list):
    sys.exit("not a list")
for j in jobs:
    cover = "all" if j.get("all") else str(len([v for v in str(j.get("vmid", "")).split(",") if v])) + " guests"
    # A job with no node runs on every node, so a stop-mode job with covers=all and node=any stops
    # every guest in the cluster (PET-635).
    print("job %s: schedule=%s storage=%s mode=%s enabled=%s covers=%s node=%s exclude=%s" % (
        j.get("id", "?"), j.get("schedule", j.get("starttime", "?")), j.get("storage", "?"),
        j.get("mode", "?"), "no" if str(j.get("enabled", 1)) == "0" else "yes", cover,
        j.get("node") or "any", j.get("exclude") or "none"))
print("probe backup_jobs: %d job(s) read from /cluster/backup" % len(jobs))
' || continue
      exit 0
    fi
  done
  echo "FAILED: no node answered pvesh for /cluster/backup, so no job was read." >&2; exit 1
fi

# node_tasks reads the Proxmox task log of one node for one guest (`pvesh get /nodes/<node>/tasks --vmid`) and
# prints, per task, the start time in UTC, the type (vzstart, vzstop, vzdump and so on), the user that ran it
# (root@pam, or an API token rejoined as user@realm!tokenid) and the status. Use it to answer who started or stopped a
# guest. node must be pve01, pve02 or pve03, vmid is 3 to 9 digits and limit is 1 to 20 (default 10). It prints
# no task log lines, only the fields above, and its last line says how many tasks were read, so an empty answer
# reads as "0 task(s)", never as a pass.
if [ "$PROBE" = node_tasks ]; then
  only node vmid limit
  need vmid
  [[ "${KV[vmid]}" =~ ^[0-9]{3,9}$ ]] || die "vmid must be 3 to 9 digits"
  LIMIT="${KV[limit]:-10}"
  [[ "$LIMIT" =~ ^([1-9]|1[0-9]|20)$ ]] || die "limit must be 1 to 20"
  NODE_NAME="${KV[node]:-pve03}"
  case "$NODE_NAME" in pve01) NIP=192.168.50.12 ;; pve02) NIP=192.168.50.11 ;; pve03) NIP=192.168.50.10 ;; *) die "node must be pve01, pve02 or pve03" ;; esac
  TASKS="$(ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$NIP" "pvesh get /nodes/$NODE_NAME/tasks --vmid ${KV[vmid]} --limit $LIMIT --output-format json" 2>/dev/null)" \
    && [ -n "$TASKS" ] || { echo "FAILED: $NODE_NAME did not answer for the task log of ${KV[vmid]}, so nothing was examined." >&2; exit 1; }
  printf '%s' "$TASKS" | python3 -c '
import json, re, sys, time
tasks = json.load(sys.stdin)
if not isinstance(tasks, list):
    sys.exit("FAILED: the task list is not a list")
safe = re.compile(r"[^A-Za-z0-9@._!-]")
def caller(x):
    # Proxmox splits an API token caller into user and tokenid, so rejoin them as user!tokenid.
    u = str(x.get("user", "?"))
    return u + "!" + str(x["tokenid"]) if x.get("tokenid") else u
for x in tasks:
    print("task start=%sZ type=%s user=%s status=%s" % (
        time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(x.get("starttime", 0))),
        safe.sub("?", str(x.get("type", "?")))[:24], safe.sub("?", caller(x))[:64],
        safe.sub("?", str(x.get("status", "running")))[:40]))
print("probe node_tasks: read %d task(s) for guest %s on %s" % (len(tasks), sys.argv[1], sys.argv[2]))
' "${KV[vmid]}" "$NODE_NAME"
  exit 0
fi

# ollama_ps asks Ollama on CT 246 (port 11434, or port=11435 for the 1660 SUPER lane) which models it holds in memory (GET /api/ps) and prints, per model,
# the name, total size, the share in VRAM and when it unloads. It reaches the LAN directly from the
# runner, so it needs no 237 and no node. An empty list is a valid answer ("0 model(s) loaded"); an
# unreachable server or a body that is not the expected JSON fails.
if [ "$PROBE" = ollama_ps ]; then
  # Optional port=11434|11435, or host=laptop for PETE-AI (192.168.50.182:11434). Any other value is refused.
  OHOST=192.168.50.246
  OPORT=11434
  case "$ARGS" in
    "") ;;
    port=11434|port=11435) OPORT="${ARGS#port=}" ;;
    host=laptop) OHOST=192.168.50.182 ;;
    *) die "ollama_ps takes no args, port=11434, port=11435 or host=laptop" ;;
  esac
  J="$(curl -sS --fail -m 10 "http://${OHOST}:${OPORT}/api/ps" 2>/dev/null)" \
    || { echo "FAILED: Ollama on ${OHOST}:${OPORT} did not answer /api/ps, so no model was read." >&2; exit 1; }
  T="$(curl -sS --fail -m 10 "http://${OHOST}:${OPORT}/api/tags" 2>/dev/null)" \
    || { echo "FAILED: Ollama on ${OHOST}:${OPORT} did not answer /api/tags." >&2; exit 1; }
  printf '%s\n%s' "$J" "$T" | python3 -c '
import json, sys
lines = sys.stdin.read().split("\n", 1)
d, t = json.loads(lines[0]), json.loads(lines[1])
m = d.get("models")
if not isinstance(m, list) or not isinstance(t.get("models"), list):
    sys.exit("FAILED: /api/ps or /api/tags returned no models list")
for x in m:
    size, vram = int(x.get("size", 0)), int(x.get("size_vram", 0))
    pct = "%d%%" % (100 * vram // size) if size else "?"
    print("model %s: size=%.1fGiB vram=%s expires=%s" % (str(x.get("name", "?"))[:80], size / 2**30, pct, str(x.get("expires_at", "?"))[:25]))
print("pulled: " + ", ".join(sorted(str(x.get("name", "?"))[:60] for x in t["models"])))
print("probe ollama_ps: %d model(s) loaded on %s port %s, %d pulled" % (len(m), sys.argv[1], sys.argv[2], len(t["models"])))
' "${OHOST}" "$OPORT" || { echo "FAILED: /api/ps did not return the expected JSON." >&2; exit 1; }
  exit 0
fi

# prometheus reads the alert rules on metrics-240 (PET-914 read-back). Prometheus listens on 127.0.0.1 there,
# so the script finds the node that holds 240 and runs a fixed Python program inside it over `pct exec`.
# metric-alerts, not Prometheus, evaluates this lab's rules from /etc/metric-alerts/rules.json, so the
# probe prints both: those rules with the series each one returns now, Prometheus's own /api/v1/rules
# and /api/v1/alerts, and the target count. The caller supplies no value. It prints names, counts and
# health, never an expression's result labels beyond the metric name. A store that answers nothing or a
# rules file that does not parse fails.
REMOTE_PROM='import json, re, sys, urllib.parse, urllib.request
P = "http://127.0.0.1:9090"
def get(path, **q):
    u = P + path + ("?" + urllib.parse.urlencode(q) if q else "")
    with urllib.request.urlopen(u, timeout=15) as r:
        b = json.load(r)
    if b.get("status") != "success":
        sys.exit("FAILED: %s answered status %s" % (path, b.get("status")))
    return b["data"]
try:
    rules = json.load(open("/etc/metric-alerts/rules.json"))
except (OSError, ValueError) as e:
    sys.exit("FAILED: /etc/metric-alerts/rules.json did not read: %s" % e)
if not rules:
    sys.exit("FAILED: /etc/metric-alerts/rules.json holds no rules, so nothing was examined")
def metrics(expr):
    e = re.sub(r"\[[^]]*\]", "", re.sub(r"\{[^}]*\}", "", expr))
    e = re.sub(r"\b(by|without|on|ignoring)\s*\([^)]*\)", "", e)
    skip = ("by", "without", "on", "ignoring", "group_left", "group_right", "bool", "and", "or", "unless", "offset", "inf", "nan")
    return sorted(set(m for m in re.findall(r"[a-zA-Z_:][a-zA-Z0-9_:]*(?![a-zA-Z0-9_:]|\s*\()", e) if m not in skip))
def labels(m):
    return ",".join("%s=%s" % (k, str(m[k])[:60]) for k in sorted(m) if k != "__name__") or "no labels"
firing = 0
absent = 0
for r in rules:
    try:
        res = get("/api/v1/query", query=r["expr"])["result"]
        present = []
        for name in metrics(r["expr"]):
            c = get("/api/v1/query", query="count(%s)" % name)["result"]
            n = int(float(c[0]["value"][1])) if c else 0
            absent += 0 if n else 1
            present.append("%s=%s" % (name, n if n else "ABSENT"))
        print("metric-alerts rule %s: in rules.json, for_runs=%s, %d series now, metrics: %s" % (r["name"], r.get("for_runs", 1), len(res), " ".join(present) or "none found"))
        for x in res[:10]:
            print("  firing %s: %s" % (r["name"], labels(x["metric"])))
        firing += 1 if res else 0
    except Exception as e:
        print("metric-alerts rule %s: QUERY FAILED: %s" % (r["name"], str(e)[:120]))
        sys.exit("FAILED: the store did not answer for rule %s" % r["name"])
groups = get("/api/v1/rules")["groups"]
nrules = 0
for g in groups:
    for r in g["rules"]:
        nrules += 1
        print("prometheus rule %s/%s: type=%s health=%s state=%s" % (g["name"], r["name"], r["type"], r.get("health", "?"), r.get("state", "-")))
alerts = get("/api/v1/alerts")["alerts"]
for a in alerts:
    print("prometheus alert %s: %s" % (a["labels"].get("alertname", "?"), a["state"]))
t = get("/api/v1/targets", state="active")["activeTargets"]
if not t:
    sys.exit("FAILED: Prometheus lists no active targets, so the store is not scraping")
up = sum(1 for x in t if x["health"] == "up")
for x in t:
    if x["health"] != "up":
        print("down target %s %s: %s" % (x["labels"].get("job", "?"), x["labels"].get("instance", "?"), str(x.get("lastError", ""))[:100]))
print("probe prometheus: read %d metric-alerts rules (%d with series now, %d metrics absent), %d Prometheus rules in %d groups, %d alerts, %d of %d targets up" % (len(rules), firing, absent, nrules, len(groups), len(alerts), up, len(t)))'
if [ "$PROBE" = prometheus ]; then
  [ -z "$ARGS" ] || die "prometheus takes no args"
  PN=""
  for n in 192.168.50.10 192.168.50.11 192.168.50.12; do
    if ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$n" 'pct status 240' 2>/dev/null | grep -q 'status: running'; then PN="$n"; break; fi
  done
  [ -n "$PN" ] || { echo "FAILED: no node reports LXC 240 running, so nothing was examined." >&2; exit 1; }
  ssh -o ConnectTimeout=8 -o BatchMode=yes "$PN" 'pct exec 240 -- python3 -c "$(cat)"' <<<"$REMOTE_PROM" \
    || { echo "FAILED: the Prometheus read on 240 failed, so no rule was confirmed." >&2; exit 1; }
  exit 0
fi

# vault_audit reads Vault's audit lines from Loki on metrics-240 (the vault-audit-watch role). It prints what
# Vault was asked in the window: one line per caller, operation, path prefix and address, with a count, largest
# first, at most 60. A path is cut to its first three segments, and a kv path to its mount and kind, so no secret's name prints. It then prints
# the findings vault-audit-watch recorded in the same window. A caller is an auth role or a policy set; a token
# and an accessor never print, and the audit device stores both as HMACs. The last line says how many lines
# were read, so an empty window reads as "0 lines", never as a pass. Remote text prints with control
# characters replaced and "::" broken, so a pushed fake line cannot forge a summary or a workflow command.
# It runs the installed watch
# as a module, so the probe and the timer parse a line the same way.
REMOTE_VAULT_AUDIT='import collections, importlib.machinery, importlib.util, json, sys, time
H = int(sys.argv[1])
ld = importlib.machinery.SourceFileLoader("watch", "/usr/local/sbin/vault-audit-watch")
spec = importlib.util.spec_from_loader("watch", ld); w = importlib.util.module_from_spec(spec); ld.exec_module(w)
rules = json.load(open("/etc/vault-audit-watch/rules.json"))
now = time.time(); start = int((now - H * 3600) * 1e9); end = int(now * 1e9)
lines = 0; seen = set(); c = collections.Counter(); over = ""; bad = 0; other = 0; order = ""; shapes = collections.Counter()
j = w.Joiner(rules.get("split_at") if isinstance(rules.get("split_at"), int) else w.SPLIT_AT)
def pre(path):
    parts = path.split("/")
    if parts[0] == "kv" and len(parts) > 2:
        return "/".join(parts[:2]) + "/*"
    if parts[0] in ("auth", "identity") and len(parts) > 3:
        return "/".join(parts[:3]) + "/*"
    return "/".join(parts[:3])
def clean(v, n):
    return "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in str(v))[:n].replace("::", ":?")
try:
    def rows():
        global lines
        for ts, line in w.loki_range(rules["query"], start, end):
            lines += 1
            for row in j.feed(ts, line):
                yield row
        for row in j.flush():
            yield row
    for ts, line, cut in rows():
        k = w.line_key(ts, line)
        if k in seen:
            continue
        seen.add(k)
        kind, r = w.sort_line(line)
        if kind != "audit":
            other += 1
            continue
        if not r:
            bad += 1
            # The shape of a line the watch could not read, never its text: its length, whether it
            # opens an object, how far it parses, and whether it ends one.
            at = line.find("{")
            shapes[(len(line), "opens" if 0 <= at <= 40 and line[at:at + 2] == "{\"" else "no-open", w.fit(line), "ends" if line.rstrip().endswith("}") else "no-end")] += 1
            continue
        if not cut and not order:
            # Key names only, never a value: the watch reads a cut line from its first part, which
            # holds the caller and the request only while Vault writes auth, error and request first.
            order = ",".join(clean(x, 20) for x in list(json.loads(line[line.find("{"):]))[:12])
        c[(w.caller(r), r["op"], pre(r["path"]), r["addr"], "refused" if r["error"] else "ok")] += 1
except (OverflowError, w.Crowd) as err:
    over = "; STOPPED EARLY: %s" % err
for (who, op, path, addr, res), n in c.most_common(60):
    print("audit %5d  %-34s %-7s %-44s %-16s %s" % (n, clean(who, 34), clean(op, 7), clean(path, 44), clean(addr, 16), res))
ev = 0
q = "{job=\"events\", kind=\"vault-audit\"}"
try:
    for _, line in w.loki_range(q, start, end):
        ev += 1
        if ev <= 40:
            try:
                f = json.loads(line)
                if f.get("op"):
                    f["path"] = pre(str(f.get("path")))
                print("finding " + clean(w.text_of(f), 300))
            except Exception:
                print("finding (unparseable event)")
except Exception as err:
    over += "; FINDINGS STOPPED EARLY: %s" % clean(err, 120)
print("probe vault_audit: read %d lines of the Vault unit in the last %d hours, %d cut lines judged from their first part (%d with a rest found, %d not judged), %d distinct rows to judge, %d not audit responses, %d unparsed, %d distinct rows (60 shown at most), %d findings recorded (40 shown at most), watch mode %s%s" % (lines, H, j.viewed, j.joined, j.short, len(seen), other, bad, len(c), ev, rules.get("mode"), over))
print("probe vault_audit: key order of one whole response: %s" % (order or "no whole response was read"))
print("probe vault_audit: shapes of the unparsed lines (length/opens/parses/ends x count, 12 at most): %s" % (", ".join("%d/%s/%s/%s x%d" % (k + (n,)) for k, n in shapes.most_common(12)) or "none"))'
if [ "$PROBE" = vault_audit ]; then
  only hours
  HOURS="${KV[hours]:-1}"
  [[ "$HOURS" =~ ^([1-9]|1[0-9]|2[0-4])$ ]] || die "hours must be 1 to 24"
  PN=""
  for n in 192.168.50.10 192.168.50.11 192.168.50.12; do
    if ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$n" 'pct status 240' 2>/dev/null | grep -q 'status: running'; then PN="$n"; break; fi
  done
  [ -n "$PN" ] || { echo "FAILED: no node reports LXC 240 running, so nothing was examined." >&2; exit 1; }
  ssh -o ConnectTimeout=8 -o BatchMode=yes "$PN" "pct exec 240 -- python3 -c \"\$(cat)\" $HOURS" <<<"$REMOTE_VAULT_AUDIT" \
    || { echo "FAILED: the audit read on 240 failed, so nothing was examined. Is the vault-audit-watch role deployed?" >&2; exit 1; }
  exit 0
fi

# loki_hosts asks Loki on metrics-240 which hosts pushed lines in the window, by job, with a count each. A host
# that is missing from the list shipped nothing. The last line says how many series were read, so an empty
# answer reads as "0 series" and exits 1, never as a pass. Label values print with control characters replaced.
REMOTE_LOKI_HOSTS='import json, sys, time, urllib.parse, urllib.request
H = int(sys.argv[1])
q = "sum by (host, job) (count_over_time({host=~\".+\"}[%dh]))" % H
u = "http://127.0.0.1:3100/loki/api/v1/query?" + urllib.parse.urlencode({"query": q, "time": int(time.time())})
r = json.load(urllib.request.urlopen(u, timeout=60))
rows = r["data"]["result"]
clean = lambda x: "".join(c if c.isprintable() and c != ":" else "_" for c in str(x))[:60]
out = sorted((clean(m["metric"].get("host", "?")), clean(m["metric"].get("job", "?")), int(float(m["value"][1]))) for m in rows)
for h, j, n in out:
    print("%-22s %-14s %d" % (h, j, n))
hosts = sorted(set(h for h, _, _ in out))
print("probe loki_hosts: read %d series from %d hosts in the last %d hours" % (len(out), len(hosts), H))
sys.exit(0 if out else 1)'
if [ "$PROBE" = loki_hosts ]; then
  only hours
  HOURS="${KV[hours]:-1}"
  [[ "$HOURS" =~ ^([1-9]|1[0-9]|2[0-4])$ ]] || die "hours must be 1 to 24"
  PN=""
  for n in 192.168.50.10 192.168.50.11 192.168.50.12; do
    if ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$n" 'pct status 240' 2>/dev/null | grep -q 'status: running'; then PN="$n"; break; fi
  done
  [ -n "$PN" ] || { echo "FAILED: no node reports LXC 240 running, so nothing was examined." >&2; exit 1; }
  ssh -o ConnectTimeout=8 -o BatchMode=yes "$PN" "pct exec 240 -- python3 -c \"\$(cat)\" $HOURS" <<<"$REMOTE_LOKI_HOSTS" \
    || { echo "FAILED: the Loki read on 240 failed or returned no series, so no host was confirmed." >&2; exit 1; }
  exit 0
fi

# loki_top asks Loki on metrics-240 where the volume is, so a thread can find warning spam without a Mac report.
# Without host=, it prints the 30 largest (host, unit, level) series in the window with a count each. With
# host=<name>, it reads up to 5000 of that host's newest lines, replaces digits and hex runs with N, and prints
# the 25 most common line shapes with a count, each cut to 160 characters and with token-shaped strings
# replaced by [redacted] before the digits are masked. The last line says how many series or lines were read and whether the line cap
# cut the read, so an empty answer reads as "0", exits 1, and never passes. Label values and text print with
# control characters replaced and ":" broken, so a pushed fake line cannot forge a summary.
REMOTE_LOKI_TOP='import collections, json, re, sys, time, urllib.parse, urllib.request
H = int(sys.argv[1]); HOST = sys.argv[2]
clean = lambda x, n=60: "".join(c if c.isprintable() and c != ":" else "_" for c in str(x))[:n]
def get(path, **p):
    return json.load(urllib.request.urlopen("http://127.0.0.1:3100" + path + "?" + urllib.parse.urlencode(p), timeout=90))["data"]["result"]
now = int(time.time())
if HOST == "-":
    rows = get("/loki/api/v1/query", query="sum by (host, unit, level) (count_over_time({host=~\".+\"}[%dh]))" % H, time=now)
    out = sorted(((clean(m["metric"].get("host", "?")), clean(m["metric"].get("unit", "?")), clean(m["metric"].get("level", "?")), int(float(m["value"][1]))) for m in rows), key=lambda r: -r[3])
    for h, u, l, n in out[:30]:
        print("%-20s %-34s %-10s %d" % (h, u, l, n))
    print("probe loki_top: read %d series in the last %d hours, 30 shown at most, total %d lines" % (len(out), H, sum(r[3] for r in out)))
    sys.exit(0 if out else 1)
CAP = 5000
res = get("/loki/api/v1/query_range", query="{host=\"%s\"}" % HOST, start=(now - H * 3600) * 10**9, end=now * 10**9, limit=CAP, direction="backward")
shapes = collections.Counter(); n = 0
tok = re.compile(r"[A-Za-z0-9_\-]{32,}")
for st in res:
    for ts, line in st["values"]:
        n += 1
        shapes[re.sub(r"0x[0-9a-fA-F]+|[0-9a-fA-F]{8,}|\d+", "N", tok.sub("[redacted]", line))[:160]] += 1
for k, c in shapes.most_common(25):
    print("%6d  %s" % (c, clean(k, 160)))
print("probe loki_top: read %d lines of host %s in the last %d hours, %d shapes, %s" % (n, clean(HOST), H, len(shapes), "CAPPED at %d, the oldest lines are not counted" % CAP if n >= CAP else "whole window read"))
sys.exit(0 if n else 1)'
if [ "$PROBE" = loki_top ]; then
  only hours host
  HOURS="${KV[hours]:-24}"
  [[ "$HOURS" =~ ^([1-9]|1[0-9]|2[0-4])$ ]] || die "hours must be 1 to 24"
  LHOST="${KV[host]:--}"
  [[ "$LHOST" =~ ^(-|[a-z0-9][a-z0-9-]{0,39})$ ]] || die "host must be a lowercase host label"
  PN=""
  for n in 192.168.50.10 192.168.50.11 192.168.50.12; do
    if ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$n" 'pct status 240' 2>/dev/null | grep -q 'status: running'; then PN="$n"; break; fi
  done
  [ -n "$PN" ] || { echo "FAILED: no node reports LXC 240 running, so nothing was examined." >&2; exit 1; }
  ssh -o ConnectTimeout=8 -o BatchMode=yes "$PN" "pct exec 240 -- python3 -c \"\$(cat)\" $HOURS $LHOST" <<<"$REMOTE_LOKI_TOP" \
    || { echo "FAILED: the Loki read on 240 failed or returned nothing, so no volume was confirmed." >&2; exit 1; }
  exit 0
fi

# capacity, backups, gpu, failed_units and unit_state (PET-1356) send scripts/lab-node-reads.py to a node on
# stdin. The program holds every command; the only value from the caller is unit_state's vmid, which must be
# three digits here and a row of the program's table there. capacity and backups ask the first node that answers,
# because the cluster API covers all three. gpu and failed_units ask every node, and a node that does not answer
# fails the run after the others print.
case "$PROBE" in
  capacity|backups|gpu|failed_units|unit_state)
    READS="$(dirname "${BASH_SOURCE[0]}")/lab-node-reads.py"
    [ -r "$READS" ] || { echo "FAILED: $READS is missing, so nothing was examined." >&2; exit 1; }
    WHAT="$PROBE"
    if [ "$PROBE" = unit_state ]; then
      only vmid; need vmid
      [[ "${KV[vmid]}" =~ ^[0-9]{3}$ ]] || die "vmid must be 3 digits"
      WHAT="$PROBE ${KV[vmid]}"
    else
      [ -z "$ARGS" ] || die "$PROBE takes no args"
    fi
    BAD=0; ANSWERED=0; TOTALS=""
    for n in 192.168.50.10 192.168.50.11 192.168.50.12; do
      RC=0
      OUT="$(ssh -o ConnectTimeout=8 -o BatchMode=yes "$n" "python3 - $WHAT" < "$READS")" || RC=$?
      [ -z "$OUT" ] || printf '%s\n' "$OUT"
      LINE="$(printf '%s\n' "$OUT" | sed -n "s/^probe $PROBE: //p" | tail -1)"
      [ -z "$LINE" ] || TOTALS="$TOTALS [$LINE]"
      [ "$RC" != 2 ] || exit 2
      case "$PROBE" in
        capacity|backups) [ "$RC" != 0 ] || exit 0 ;;
        unit_state)
          [ "$RC" != 0 ] || exit 0
          # 3 is "not on this node". Any other code from the node that holds it, or no answer, is kept.
          [ "$RC" = 3 ] || BAD=$((BAD+1)) ;;
        *) if [ "$RC" = 0 ]; then ANSWERED=$((ANSWERED+1)); else echo "FAILED: node $n exited $RC for $PROBE." >&2; BAD=$((BAD+1)); fi ;;
      esac
    done
    case "$PROBE" in
      capacity|backups) echo "FAILED: no node completed $PROBE." >&2; exit 1 ;;
      unit_state) echo "FAILED: CT ${KV[vmid]} was not read: it runs on no node that answered, or its read failed ($BAD node(s) with an error)." >&2; exit 1 ;;
      *) echo "probe $PROBE: $ANSWERED of 3 nodes passed:${TOTALS:- nothing read}"; [ "$BAD" = 0 ] || exit 1; exit 0 ;;
    esac ;;
esac

# guest_unit reads one fixed systemd unit inside one fixed guest, through the node's `pct exec` (PET-914
# follow-up: Prometheus could not scrape node-exporter on Authentik, CT 119, while login worked). The caller
# names a VMID from the table below and nothing else: the unit, the port and every command are fixed. It
# prints the unit's active state, restart count and start time, whether its port is listening, the last
# 15 journal lines of the unit (cut to 200 characters), and whether the node holds a Proxmox firewall file
# for the guest. A unit that is inactive is a valid answer and exits 0; the summary line says so. A guest
# that is not running, or a read that fails, exits 1.
REMOTE_UNIT='U="$1"; PT="$2"
# Informational: socket activation would keep port 22 open while ssh.service is stopped. Never fatal.
if [ "$U" = ssh ]; then echo "SocketState=$(systemctl is-active ssh.socket 2>&1) SocketEnabled=$(systemctl is-enabled ssh.socket 2>&1)"; fi
SHOW=$(systemctl show "$U" -p ActiveState -p SubState -p NRestarts -p ActiveEnterTimestamp --no-pager 2>&1); R=$?; echo "$SHOW"; echo "ShowExit=$R"
SOCK=$(ss -ltn 2>&1); R=$?; echo "SsExit=$R"
if printf "%s\n" "$SOCK" | grep -q ":$PT "; then echo Listening=yes; else echo Listening=no; fi
echo ---
# For sshd, only systemd'"'"'s own lines (started, stopped, failed): sshd'"'"'s lines name callers and
# user names, and this log is public.
if [ "$U" = ssh ]; then JR=$(journalctl -u "$U" _PID=1 -n 15 --no-pager -o short-iso 2>&1); R=$?
else JR=$(journalctl -u "$U" -n 15 --no-pager -o short-iso 2>&1); R=$?; fi; echo "JournalExit=$R"
printf "%s\n" "$JR"'
# 218 is a Lab Villains decoy (PET-954): its sshd is Kuma's health check, reached through the gateway
# at 192.168.50.214:10218, so the reach checks use that address and port instead of the guest's own.
declare -A GU_UNIT=([119]=prometheus-node-exporter [218]=ssh)
declare -A GU_PORT=([119]=9100 [218]=22)
declare -A GU_REACH=([218]=192.168.50.214:10218)  # ip:port, IPv4 only (the split below cuts at the last colon)
if [ "$PROBE" = guest_unit ]; then
  only vmid
  need vmid
  [[ "${KV[vmid]}" =~ ^[0-9]{3}$ && -n "${GU_UNIT[${KV[vmid]}]:-}" ]] || die "vmid must be one of: ${!GU_UNIT[*]}"
  V="${KV[vmid]}"; U="${GU_UNIT[$V]}"; PT="${GU_PORT[$V]}"
  GN=""
  for n in 192.168.50.10 192.168.50.11 192.168.50.12; do
    if ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$n" "pct status $V" 2>/dev/null | grep -q 'status: running'; then GN="$n"; break; fi
  done
  [ -n "$GN" ] || { echo "FAILED: no node reports LXC $V running, so nothing was examined." >&2; exit 1; }
  # The program travels on stdin and takes the unit and port as arguments, both from the table above.
  # Each read prints its own exit code, so a failed `ss` or `journalctl` cannot read as a closed port
  # or an empty journal.
  OUT="$(ssh -o ConnectTimeout=8 -o BatchMode=yes "$GN" "pct exec $V -- sh -s -- $U $PT" <<<"$REMOTE_UNIT")" \
    || { echo "FAILED: the read inside CT $V failed, so $U was not examined." >&2; exit 1; }
  FW="$(ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$GN" "if test -f /etc/pve/firewall/$V.fw; then echo present; else echo absent; fi")" \
    || { echo "FAILED: the node could not say whether a firewall file exists for CT $V." >&2; exit 1; }
  printf '%s\n' "$OUT" | cut -c1-200
  echo "FirewallFile=$FW"
  # Where a scrape is dropped (PET-958 follow-up: Prometheus on 240 timed out on 119:9100 while the unit
  # listened). Three fixed reads, each printing its own result so none reads as success when it fails:
  # the guest's own filter policy, a TCP connect from the node that holds the guest, and one from CT 240.
  # A failed read here is reported, not fatal: the unit read above already stands.
  GIP="192.168.50.$V"; RPT="$PT"
  if [ -n "${GU_REACH[$V]:-}" ]; then GIP="${GU_REACH[$V]%:*}"; RPT="${GU_REACH[$V]#*:}"; fi
  echo "--- reach"
  echo "GuestFilter: $(ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$GN" "pct exec $V -- sh -c 'iptables -S INPUT 2>&1 | head -5; nft list ruleset 2>&1 | head -5'" | tr '\n' ';' | cut -c1-300)"
  echo "NodeConnect($GN->$GIP:$RPT): $(ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$GN" "timeout 4 bash -c 'exec 3<>/dev/tcp/$GIP/$RPT' >/dev/null 2>&1 && echo open || echo blocked")"
  for m in 192.168.50.10 192.168.50.11 192.168.50.12; do
    if ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$m" 'pct status 240' 2>/dev/null | grep -q 'status: running'; then
      echo "Ct240Connect($m: 240->$GIP:$RPT): $(ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$m" "pct exec 240 -- timeout 4 bash -c 'exec 3<>/dev/tcp/$GIP/$RPT' >/dev/null 2>&1 && echo open || echo blocked")"
      break
    fi
  done
  for k in ShowExit SsExit JournalExit; do
    [ "$(sed -n "s/^$k=//p" <<<"$OUT" | head -1)" = 0 ] \
      || { echo "FAILED: $k was not 0 inside CT $V, so $U was only partly examined." >&2; exit 1; }
  done
  AS="$(sed -n 's/^ActiveState=//p' <<<"$OUT" | head -1)"; LS="$(sed -n 's/^Listening=//p' <<<"$OUT" | head -1)"
  [ -n "$AS" ] || { echo "FAILED: no ActiveState came back for $U in CT $V." >&2; exit 1; }
  echo "probe guest_unit: read $U in CT $V on node $GN: active=$AS, listening on $PT=${LS:-unknown}"
  exit 0
fi

# Find the node that holds 237 now; guests move (PET-334).
NODE=""
for n in 192.168.50.10 192.168.50.11 192.168.50.12; do
  if ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$n" 'pct status 237' 2>/dev/null | grep -q 'status: running'; then NODE="$n"; break; fi
done
[ -n "$NODE" ] || { echo "FAILED: no node reports LXC 237 running, so nothing was examined." >&2; exit 1; }
in237() { ssh -n -o ConnectTimeout=8 -o BatchMode=yes "$NODE" "pct exec 237 -- sh -c '$1'"; }

# 237 has no curl, so an HTTP call goes through bash's /dev/tcp. The script travels on stdin and
# takes the base64 body and the kind (mtrace or ask) as arguments, so no value is shell source.
# It reads the token from lab-agent.env as root, sends it only to its own socket, and prints the
# response body and a final "HTTP <code>" line.
REMOTE_POST='set -u
B="$1"; KIND="$2"; ENVF=/etc/lab-agent/lab-agent.env
get() { sed -n "s/^$1=//p" "$ENVF" | head -1; }
if [ "$KIND" = mtrace ]; then T=$(get LAB_MTRACE_TOKEN); U=$(get LAB_MTRACE_URL); U=${U:-http://192.168.50.237:8237}; P=/api/tool/trace_request
else T=$(get LAB_ASK_TOKEN); U=http://127.0.0.1:$(get LAB_PORT); U=${U%:}; P=/v1/media/ask; fi
case "$U" in http://127.0.0.1) U=http://127.0.0.1:3016 ;; esac
[ -n "$T" ] || { echo NO_TOKEN; exit 3; }
HP=${U#http://}; H=${HP%%:*}; PT=${HP##*:}
BODY=$(printf %s "$B" | base64 -d)
exec 3<>/dev/tcp/"$H"/"$PT" || exit 4
printf "POST %s HTTP/1.0\r\nHost: %s\r\nAuthorization: Bearer %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" "$P" "$H" "$T" "${#BODY}" "$BODY" >&3
RESP=$(timeout 120 cat <&3)
CODE=$(printf "%s" "$RESP" | head -1 | cut -d" " -f2)
printf "%s\n" "${RESP#*$'"'"'\r\n\r\n'"'"'}"
echo "HTTP $CODE"'
post237() { ssh -o ConnectTimeout=8 -o BatchMode=yes "$NODE" "pct exec 237 -- bash -s -- $1 $2" <<<"$REMOTE_POST"; }

# GET /health on a port of 237 itself. The script travels on stdin and takes only the port, which
# the caller never chooses. Prints the body, then a final "HTTP <code>" line.
REMOTE_GET='set -u
exec 3<>/dev/tcp/127.0.0.1/"$1" || { echo "HTTP none"; exit 4; }
printf "GET /health HTTP/1.0\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n" >&3
RESP=$(timeout 20 cat <&3)
CODE=$(printf "%s" "$RESP" | head -1 | cut -d" " -f2)
printf "%s\n" "${RESP#*$'"'"'\r\n\r\n'"'"'}"
echo "HTTP $CODE"'

TS='^20[0-9]{2}-[01][0-9]-[0-3][0-9]T[0-2][0-9]:[0-5][0-9]:[0-5][0-9]$'

case "$PROBE" in
  journal)
    only unit since until mode
    need unit; need since; need until
    [[ "${KV[unit]}" =~ ^(mtrace|pete-bot|lab-agent)$ ]] || die "unit must be mtrace, pete-bot or lab-agent"
    [[ "${KV[since]}" =~ $TS && "${KV[until]}" =~ $TS ]] || die "since and until must look like 2026-11-07T08:12:00 (UTC)"
    MODE="${KV[mode]:-count}"
    [[ "$MODE" =~ ^(callers|lines|count)$ ]] || die "mode must be callers, lines or count"
    S="${KV[since]/T/ }"; U="${KV[until]/T/ }"
    TMP="$(mktemp)"; trap 'rm -f "$TMP"' EXIT
    in237 "journalctl -u ${KV[unit]} --since \"$S\" --until \"$U\" --utc --no-pager -o cat" > "$TMP" 2>/dev/null \
      || { echo "FAILED: journalctl on 237 failed, so nothing was examined." >&2; exit 1; }
    N="$(wc -l < "$TMP")"
    case "$MODE" in
      callers)
        echo "caller values in ${KV[unit]} from $S to $U UTC (count of lines each):"
        grep -oE 'caller=[A-Za-z0-9_-]{1,40}' "$TMP" | sort | uniq -c | sort -rn || true
        C="$(grep -cE 'caller=' "$TMP" || true)"
        echo "probe journal: read $N lines, $C carry caller=" ;;
      lines)
        grep -E 'media ask answered|media ask failed|media act (done|failed)|machine (shadow|handoff|shadow failed|state)' "$TMP" | cut -c1-300 || true
        C="$(grep -cE 'media ask answered|media ask failed|media act (done|failed)|machine (shadow|handoff|shadow failed|state)' "$TMP" || true)"
        echo "probe journal: read $N lines, $C match a media ask, act or machine phrase" ;;
      count) echo "probe journal: read $N lines of ${KV[unit]} from $S to $U UTC" ;;
    esac
    [ "$N" -gt 0 ] || { echo "FAILED: the window held 0 lines, so nothing was examined." >&2; exit 1; } ;;

  health)
    only service
    SVC="${KV[service]:-all}"
    [[ "$SVC" =~ ^(all|pete-bot|lab-agent|llm-gateway)$ ]] || die "service must be pete-bot, lab-agent or llm-gateway"
    # A fixed table: the caller names a service, never a port or a path.
    declare -A HPORT=([pete-bot]=3015 [lab-agent]=3016 [llm-gateway]=3100)
    TARGETS=(pete-bot lab-agent llm-gateway); [ "$SVC" = all ] || TARGETS=("$SVC")
    BAD=0
    for t in "${TARGETS[@]}"; do
      OUT="$(ssh -o ConnectTimeout=8 -o BatchMode=yes "$NODE" "pct exec 237 -- bash -s -- ${HPORT[$t]}" <<<"$REMOTE_GET")" \
        || OUT="HTTP none"
      CODE="$(printf '%s\n' "$OUT" | sed -n 's/^HTTP //p' | tail -1)"
      echo "--- $t /health: HTTP ${CODE:-none}"
      printf '%s\n' "$OUT" | grep -v '^HTTP ' | cut -c1-600
      [ "${CODE:-}" = 200 ] || BAD=$((BAD+1))
    done
    echo "probe health: read ${#TARGETS[@]} service(s) on 237, $BAD not HTTP 200"
    [ "$BAD" = 0 ] || exit 1 ;;

  hippocampus)
    # Claude's home box on LXC 253 (CHG-0005, PET-1152): an independent read of its /health from 237 over the LAN,
    # so the deploy play's own check is not the only proof. The address and port are fixed; the caller supplies nothing.
    only
    OUT="$(ssh -o ConnectTimeout=8 -o BatchMode=yes "$NODE" "pct exec 237 -- bash -s" <<'REMOTE'
set -u
exec 3<>/dev/tcp/192.168.50.253/8530 || { echo "HTTP none"; exit 4; }
printf "GET /health HTTP/1.0\r\nHost: 192.168.50.253\r\nConnection: close\r\n\r\n" >&3
RESP=$(timeout 20 cat <&3)
CODE=$(printf "%s" "$RESP" | head -1 | cut -d" " -f2)
printf "%s\n" "${RESP##*$'\r\n\r\n'}"
echo "HTTP $CODE"
REMOTE
)" || OUT="HTTP none"
    CODE="$(printf '%s\n' "$OUT" | sed -n 's/^HTTP //p' | tail -1)"
    BODY="$(printf '%s\n' "$OUT" | grep -v '^HTTP ' | cut -c1-300)"
    echo "--- hippocampus /health: HTTP ${CODE:-none}"
    echo "$BODY"
    FLAGS=0
    for f in ok journal notes; do [[ "$BODY" =~ \"$f\"[[:space:]]*:[[:space:]]*true ]] && FLAGS=$((FLAGS+1)); done
    echo "probe hippocampus: read 1 service on 253 from 237, HTTP ${CODE:-none}, $FLAGS of 3 flags true (ok, journal, notes)"
    [ "${CODE:-}" = 200 ] && [ "$FLAGS" = 3 ] || exit 1 ;;

  warehouse)
    # The log warehouse on LXC 254 (CHG-0013, PET-1203): an independent read of what landed. ClickHouse and the tap
    # listen on 127.0.0.1 there, so the command runs inside the guest through its node. The caller supplies nothing.
    only
    OUT="$(ssh -o ConnectTimeout=8 -o BatchMode=yes "$NODE" "pct exec 254 -- bash -s" <<'REMOTE'
set -u
ch() { curl -sS -m 20 --data-binary "$1" http://127.0.0.1:8123/ 2>&1 | head -c 300; }
echo "lab_logs_rows=$(ch 'SELECT count() FROM raw.lab_logs')"
echo "lab_logs_hosts=$(ch 'SELECT uniqExact(host) FROM raw.lab_logs')"
echo "lab_logs_newest=$(ch 'SELECT max(ts) FROM raw.lab_logs')"
echo "lab_logs_oldest=$(ch 'SELECT min(ts) FROM raw.lab_logs')"
echo "lab_logs_last_hour=$(ch 'SELECT count() FROM raw.lab_logs WHERE ts > now() - INTERVAL 1 HOUR')"
echo "dead_letter_rows=$(ch 'SELECT count() FROM raw.dead_letter')"
echo "llm_calls_rows=$(ch 'SELECT count() FROM raw.llm_calls')"
echo "metrics_rows=$(ch 'SELECT count() FROM raw.metrics')"
echo "metrics_series_last_hour=$(ch 'SELECT uniqExact(metric, host, target) FROM raw.metrics WHERE ts > now() - INTERVAL 1 HOUR')"
echo "raw_tables=$(ch "SELECT count() FROM system.tables WHERE database = 'raw'")"
echo "disk_bytes_lab_logs=$(ch "SELECT sum(bytes_on_disk) FROM system.parts WHERE active AND database = 'raw' AND table = 'lab_logs'")"
S=$(date +%s%N)
echo "top_unit_query=$(ch 'SELECT unit, count() AS n FROM raw.lab_logs GROUP BY unit ORDER BY n DESC LIMIT 1' | tr '\t' ' ')"
echo "top_unit_query_ms=$(( ($(date +%s%N) - S) / 1000000 ))"
echo "tap_health=$(curl -sS -m 10 http://127.0.0.1:8531/health 2>&1 | head -c 200)"
echo "dagster=$(systemctl is-active medulla-dagster 2>&1 | head -c 40)"
echo "dagster_last_runs=$(/usr/bin/python3 -c 'import sqlite3; c=sqlite3.connect("file:/opt/medulla/data/dagster/history/runs.db?mode=ro", uri=True); print(", ".join(f"{s} {t}" for s,t in c.execute("select status, create_timestamp from runs order by id desc limit 3")) or "none")' 2>&1 | tail -1 | head -c 200)"
for m in errors_per_host_week noisy_units llm_cost_per_gpu_lane_day ci_jobs_per_day merge_desk_decisions_per_day uptime_per_target_day; do
  echo "mart_$m=$(ch "SELECT count() FROM analytics.$m" | tr '\n' ' ' | head -c 80)"
done
# Why rows stop: the tap's own journal lines hold counts and error names only. ClickHouse errors print a name and a count, never a message.
echo "--- tap journal (last 12 lines)"
journalctl -u medulla --no-pager -n 12 -o cat 2>&1 | cut -c1-200
echo "--- clickhouse errors since start (name, count)"
ch "SELECT name, value FROM system.errors WHERE value > 0 AND name NOT IN ('UNKNOWN_TABLE') ORDER BY last_error_time DESC LIMIT 8 FORMAT TSV"
echo "--- kafka consumers (table, exceptions, assigned partitions)"
ch "SELECT table, length(\`exceptions.text\`) AS exceptions, length(assignments.topic) AS partitions FROM system.kafka_consumers FORMAT TSV"
echo "--- rows per five minutes, newest 8"
ch "SELECT toStartOfFiveMinutes(ts) AS t, count() FROM raw.lab_logs GROUP BY t ORDER BY t DESC LIMIT 8 FORMAT TSV"
echo "--- topic end offsets"
/opt/kafka/bin/kafka-get-offsets.sh --bootstrap-server 127.0.0.1:9092 --topic lab.logs 2>&1 | cut -c1-120 | head -3
# Domain events (PET-1246): how many of each kind the topic holds. Kinds and counts only. Deletion is by whole
# segment, so a count can reach back past the 7 day retention.
echo "--- lab.events count by kind"
offsets() { /opt/kafka/bin/kafka-get-offsets.sh --bootstrap-server 127.0.0.1:9092 --topic lab.events "$@" 2>/dev/null | awk -F: 'NF==3 && $3 ~ /^[0-9]+$/ {n+=$3; seen=1} END {if (seen) print n}'; }
END_N="$(offsets)"
BEGIN_N="$(offsets --time -2)"
EV="$(timeout 60 /opt/kafka/bin/kafka-console-consumer.sh --bootstrap-server 127.0.0.1:9092 --topic lab.events --from-beginning --timeout-ms 10000 2>/dev/null)"
READ_N="$(printf '%s' "$EV" | grep -c '"kind":"')"
# A short read must not look like zero events: compare what arrived with what the offsets say is there.
if [ -z "$END_N" ] || [ -z "$BEGIN_N" ] || [ "$READ_N" -lt "$((END_N - BEGIN_N))" ]; then
  echo "lab_events=FAILED read $READ_N, offsets ${BEGIN_N:-unknown} to ${END_N:-unknown}"
else
  echo "lab_events_read=$READ_N"
  # One per event id: a repeat of an id is the same event.
  IDS="$(printf '%s\n' "$EV" | sed -n 's/.*"id":"\([^"]*\)".*"kind":"\([A-Za-z]*\)".*/\2 \1/p' | sort -u)"
  for k in ChangeOpened ApplyQueued ApplyWaiting ApplyTapped ApplyFinished AlertFired; do
    echo "lab_events_$k=$(printf '%s\n' "$IDS" | grep -c "^$k ")"
  done
fi
REMOTE
)" || OUT=""
    printf '%s\n' "$OUT" | cut -c1-300
    ROWS="$(printf '%s\n' "$OUT" | sed -n 's/^lab_logs_rows=//p' | head -1)"
    N="$(printf '%s\n' "$OUT" | grep -c '=' || true)"
    echo "probe warehouse: read $N counters on 254, lab_logs rows ${ROWS:-none}"
    [[ "${ROWS:-}" =~ ^[0-9]+$ ]] || { echo "FAILED: ClickHouse on 254 did not return a row count, so nothing was examined." >&2; exit 1; }
    [[ "$OUT" == *"lab_events_read="* ]] || { echo "FAILED: lab.events was not read in full, so its counts were not examined." >&2; exit 1; } ;;

  warehouse_errors)
    # Error and warning counts from the log warehouse on LXC 254 (CHG-0013), by host and Eastern hour, for the lab
    # problem timeline. The run log is public, so no line text is selected: hosts, units, counts and fixed labels
    # only. It reads raw.lab_logs inside the window and keeps one row per id, because the staging view dedupes all
    # 90 days before it can filter. Newest days print first, and a section that reaches its cap fails the probe.
    only
    OUT="$(ssh -o ConnectTimeout=8 -o BatchMode=yes "$NODE" "pct exec 254 -- bash -s" <<'REMOTE'
set -euo pipefail
ch() { curl -sS --fail -m 90 --data-binary @- "http://127.0.0.1:8123/?max_execution_time=80&max_memory_usage=1500000000"; }
TZ_="'America/New_York'"
H="replaceRegexpAll(substring(host, 1, 40), '[^A-Za-z0-9._-]', '_')"
U="replaceRegexpAll(substring(replaceRegexpOne(if(unit = '', app, unit), '@.*[.]', '@.'), 1, 60), '[^A-Za-z0-9@._-]', '_')"
L="multiIf(lower(level) IN ('error','err','crit','critical','alert','emerg','fatal'), 'error', lower(level) IN ('warn','warning'), 'warning', 'other')"
IN_WINDOW="ts > now() - INTERVAL 8 DAY"
src() { echo "(SELECT ts, host, unit, app, $L AS lvl$1 FROM raw.lab_logs WHERE $IN_WINDOW LIMIT 1 BY id)"; }
echo "window=$(echo "SELECT count(), min(ts), max(ts) FROM $(src '') FORMAT TSV" | ch | tr '\t' ' ')"
section() { # name cap, query on stdin
  local out n
  out="$(ch)"
  n="$(printf '%s' "$out" | grep -c '' || true)"
  echo "--- $1"
  printf '%s\n' "$out"
  echo "rows_$1=$n"
  [ "$n" -lt "$2" ] || echo "capped=$1"
}
# host, day, level, total, then 24 counts from 00 to 23 Eastern
section hours 800 <<SQL
SELECT $H AS h, toDate(ts, $TZ_) AS d, lvl, count() AS n,
  arrayStringConcat(arrayMap(x -> toString(x), sumForEach(arrayMap(i -> toUInt8(i = toHour(ts, $TZ_)), range(24)))), ',')
FROM $(src '') WHERE lvl != 'other' GROUP BY h, d, lvl ORDER BY d DESC, h, lvl LIMIT 800 FORMAT TSV
SQL
# day, host, level, unit, count: the top 3 per host, day and level
section units 1500 <<SQL
SELECT toDate(ts, $TZ_) AS d, $H AS h, lvl, $U AS u, count() AS n
FROM $(src '') WHERE lvl != 'other' GROUP BY d, h, lvl, u ORDER BY d DESC, h, lvl, n DESC LIMIT 3 BY d, h, lvl LIMIT 1500 FORMAT TSV
SQL
# day, host, phrase, count, first and last Eastern time
section phrases 1200 <<SQL
SELECT toDate(ts, $TZ_) AS d, $H AS h, p, count() AS n,
  formatDateTime(min(ts), '%H:%i', $TZ_), formatDateTime(max(ts), '%H:%i', $TZ_)
FROM $(src ', line')
ARRAY JOIN arrayFilter((label, re) -> match(line, re),
  ['disk_full', 'io_error', 'out_of_memory', 'usb_disconnect', 'zfs_suspended', 'not_mounted', 'missing_volume', 'service_failed', 'timed_out', 'refused', 'unreachable', 'segfault'],
  ['(?i)no space left', '(?i)I/O error', '(?i)out of memory|oom-kill|NV_ERR_NO_MEMORY', '(?i)USB disconnect', '(?i)pool.*suspended|suspended.*pool', '(?i)is not mounted', '(?i)no such logical volume', 'Failed to start|Failed with result', '(?i)timed out|timeout', '(?i)connection refused|ECONNREFUSED', '(?i)no route to host|EHOSTUNREACH|unreachable', '(?i)segfault']) AS p
GROUP BY d, h, p ORDER BY d DESC, h, n DESC LIMIT 1200 FORMAT TSV
SQL
echo "done=1"
REMOTE
)" || OUT=""
    printf '%s\n' "$OUT" | cut -c1-300
    N="$(printf '%s\n' "$OUT" | sed -n 's/^window=\([0-9]*\) .*/\1/p' | head -1)"
    echo "probe warehouse_errors: read ${N:-no} rows from the last 8 days on 254, printed $(printf '%s\n' "$OUT" | grep -c "$(printf '\t')" || true) result lines"
    [[ "${N:-}" =~ ^[1-9][0-9]*$ ]] && grep -qx 'done=1' <<<"$OUT" || { echo "FAILED: the warehouse read on 254 was empty or incomplete, so the week was not examined." >&2; exit 1; }
    if grep -q '^capped=' <<<"$OUT"; then echo "FAILED: a section reached its row cap, so its oldest days are missing." >&2; exit 1; fi ;;

  gateway)
    only hours
    HRS="${KV[hours]:-24}"
    [[ "$HRS" =~ ^[0-9]{1,2}$ ]] && [ "$HRS" -ge 1 ] && [ "$HRS" -le 72 ] || die "hours must be 1 to 72"
    # Fixed command. It prints the unit's state, then counts the gateway's own llm_call audit lines in the
    # window by caller, provider and result, then by caller and result together, then the 12 most common
    # error texts cut to 80 plain characters. The audit holds hashes and counts, never prompt or response
    # text. An error text is the gateway's own words (an HTTP status, a timeout, a refused socket). A window with 0 calls is a valid answer
    # and says so; a unit that is not active fails.
    # No single quote may appear in the command: in237 wraps it in single quotes.
    OUT="$(in237 "echo unit=\$(systemctl is-active llm-gateway 2>&1 | head -1); J=\$(journalctl -u llm-gateway --since \"$HRS hours ago\" --utc --no-pager -o cat 2>/dev/null | grep -F llm_call); printf \"%s\\n\" \"\$J\" | grep -oE \"(caller|provider|result).{3}[a-z0-9_-]{1,40}\" | sort | uniq -c | sort -rn; printf \"%s\\n\" \"\$J\" | sed -nE \"s/.*\\\"caller\\\":\\\"([a-z0-9-]{1,40})\\\".*\\\"result\\\":\\\"([a-z_]{1,20})\\\".*/pair caller=\\1 result=\\2/p\" | sort | uniq -c | sort -rn; printf \"%s\\n\" \"\$J\" | grep -oE \"\\\"error\\\":\\\"[A-Za-z0-9 ._:/-]{1,80}\" | sort | uniq -c | sort -rn | head -12; echo lines=\$(printf \"%s\\n\" \"\$J\" | grep -cF llm_call)")" \
      || { echo "FAILED: reading llm-gateway on 237 failed, so nothing was examined." >&2; exit 1; }
    printf '%s\n' "$OUT"
    UNIT="$(printf '%s\n' "$OUT" | sed -n 's/^unit=//p' | head -1)"
    N="$(printf '%s\n' "$OUT" | sed -n 's/^lines=//p' | tail -1)"
    echo "probe gateway: unit ${UNIT:-unknown}, $N llm_call line(s) in the last $HRS hour(s)"
    [ "$UNIT" = active ] || exit 1 ;;

  mtrace)
    only title
    need title
    [[ "${KV[title]}" =~ ^[A-Za-z0-9\ :.,\&-]{1,80}$ ]] || die "title may hold letters, digits, space and : . , & - only, up to 80 characters"
    B64="$(printf '{"title":"%s"}' "${KV[title]}" | base64 -w0)"
    OUT="$(post237 "$B64" mtrace)" \
      || { echo "FAILED: the mtrace call failed or lab-agent holds no mtrace token." >&2; exit 1; }
    printf '%s\n' "$OUT" | cut -c1-2000
    CODE="$(printf '%s\n' "$OUT" | sed -n 's/^HTTP //p' | tail -1)"
    echo "probe mtrace: trace_request for '${KV[title]}' answered HTTP ${CODE:-none}, ${#OUT} characters read"
    [ "${CODE:-}" = 200 ] || exit 1 ;;

  media_ask)
    only question
    need question
    [[ "${KV[question]}" =~ ^[A-Za-z0-9\ :.,\&?\'-]{2,300}$ ]] || die "question may hold letters, digits, space and : . , & ? ' - only, 2 to 300 characters"
    B64="$(python3 -c 'import json,sys; print(json.dumps({"question": sys.argv[1]}))' "${KV[question]}" | base64 -w0)"
    OUT="$(post237 "$B64" ask)" \
      || { echo "FAILED: the media ask failed or lab-agent holds no ask token." >&2; exit 1; }
    printf '%s\n' "$OUT" | cut -c1-2000
    CODE="$(printf '%s\n' "$OUT" | sed -n 's/^HTTP //p' | tail -1)"
    echo "probe media_ask: one question answered HTTP ${CODE:-none}, ${#OUT} characters read"
    [ "${CODE:-}" = 200 ] || exit 1 ;;

  schedule)
    only
    # Fixed command. It prints whether /etc/mtrace.env turns the schedule on, the last six `run`
    # records of /var/lib/mtrace/schedule.jsonl (a fixed projection: time, id, phase, counters and whether an error was set; no free text, no title), and how many title records
    # each outcome holds. A title's name never reaches this public log.
    OUT="$(in237 'F=/var/lib/mtrace/schedule.jsonl; V=$(sed -n "s/^MEDIA_CONTROL_SCHEDULE=//p" /etc/mtrace.env | head -1); case "$V" in on|off) echo "MEDIA_CONTROL_SCHEDULE=$V";; "") echo "MEDIA_CONTROL_SCHEDULE=unset";; *) echo "MEDIA_CONTROL_SCHEDULE=other";; esac; if [ -f "$F" ]; then echo "logfile=present"; grep "\"type\":\"run\"" "$F" | tail -6 | while IFS= read -r L; do printf "%s\n" "$L" | grep -oE "\"(ts|runId|run|phase)\":\"[^\"]*\"|\"(searched|errors|grabbed|deferred)\":[0-9]+|\"read\":\{[^}]*\}|\"error\":\"" | tr "\n" " "; echo; done; for o in grabbed no_grab error; do echo "titles_$o=$(grep -c "\"outcome\":\"$o\"" "$F")"; done; else echo "logfile=absent"; fi')" \
      || { echo "FAILED: reading the schedule on 237 failed, so nothing was examined." >&2; exit 1; }
    printf '%s\n' "$OUT"
    ON="$(printf '%s\n' "$OUT" | grep -c '^MEDIA_CONTROL_SCHEDULE=on$' || true)"
    RUNS="$(printf '%s\n' "$OUT" | grep -c '"runId"' || true)"
    echo "probe schedule: env on=$ON, $RUNS run record(s) shown"
    [ "$ON" = 1 ] || exit 1 ;;

  *) die "'$PROBE' is not a probe (journal, mtrace, media_ask, guests, health, backup_jobs, vzdump_log, node_tasks, ollama_ps, prometheus, guest_unit, schedule, gateway, vault_audit, loki_hosts, loki_top, hippocampus, warehouse, warehouse_errors, capacity, backups, gpu, failed_units, unit_state)" ;;
esac
