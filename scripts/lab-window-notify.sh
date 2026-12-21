#!/usr/bin/env bash
# lab-window-notify — send the one failure message for a window, or the watch's miss.
#
#   lab-window-notify.sh <batch|watch> <failed|missed> <run-url> <logfile>
#
# NOTIFY_TOKEN comes from the job's Vault mint; it is the hub's token, which opens /v1/notify and /v1/post. The endpoint is overridable for tests. The message
# carries the batch, the status and the run link, and one detail line from the log. It never carries
# a token, and it fails the step when the send fails, so a lost alert is red and not quiet.
set -euo pipefail
BATCH="${1:?batch}"; STATUS="${2:?status}"; URL="${3:?run url}"; LOG="${4:?log}"
ENDPOINT="${NOTIFY_URL:-http://192.168.50.237:3015/v1/post}"
if [ -z "${NOTIFY_TOKEN:-}" ]; then
  echo "::error title=lab-window::No notify token, so the failure message could not be sent."
  exit 1
fi
HERE="$(cd "$(dirname "$0")" && pwd)"
DETAIL="$( { grep -E 'GATE\||REFUSED|FAILED|fatal|did not report|unreachable=|failed=[1-9]' "$LOG" 2>/dev/null || true; } | tail -1 | cut -c1-200)"
# The URL goes in angle brackets so Discord shows no repository card under the message.
MSG="$(python3 "$HERE/lab-window.py" message "$BATCH" "$STATUS" "${DETAIL:-No detail line in the log.} <$URL>")"
# The hub's front door (POST /v1/post). severity page reaches Discord, and the key holds a repeat of the
# same batch and status for six hours. Every post gets an AL reference in the hub's alert log.
python3 -c 'import json,sys; print(json.dumps({"from":"lab-window","message":sys.argv[1],"severity":"page","key":"lab-window-"+sys.argv[2]+"-"+sys.argv[3]}))' "$MSG" "$BATCH" "$STATUS" > "${TMPDIR:-/tmp}/lab-window-payload.json"
RESP="$(printf 'Authorization: Bearer %s\n' "$NOTIFY_TOKEN" \
  | curl -fsS -m 15 -X POST "$ENDPOINT" -H @- -H "Content-Type: application/json" \
      --data @"${TMPDIR:-/tmp}/lab-window-payload.json")"
# The hub answers 200 for a repeat or a recorded post too, and those send no message. Read `outcome`.
OUTCOME="$(printf '%s' "$RESP" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("outcome",""))' 2>/dev/null || true)"
case "$OUTCOME" in
  posted) echo "lab-window-notify: sent 1 message for $BATCH ($STATUS), $(printf '%s' "$MSG" | wc -c) characters" ;;
  repeat) echo "lab-window-notify: held as a repeat for $BATCH ($STATUS); the hub sent the first one within six hours" ;;
  *) echo "::error title=lab-window::The hub did not post the message (outcome '${OUTCOME:-unreadable}')."; exit 1 ;;
esac
