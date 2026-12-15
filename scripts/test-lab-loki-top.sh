#!/usr/bin/env bash
# Tests for the loki_top probe's embedded program in scripts/lab-probe.sh, against a fake Loki.
# It checks both query modes, the redaction order, the line cap, and the empty and error exits.
set -uo pipefail
cd "$(dirname "$0")/.."
PASS=0; FAIL=0
check(){ if [ "$2" = "$3" ]; then PASS=$((PASS+1)); else FAIL=$((FAIL+1)); printf 'FAIL %s: want [%s] got [%s]\n' "$1" "$3" "$2"; fi; }
T="$(mktemp -d)"; trap 'kill $SRV 2>/dev/null; rm -rf "$T"' EXIT

# The embedded program is the text between REMOTE_LOKI_TOP=' and the closing quote on the line that ends it.
bash -c 'source <(sed -n "/^REMOTE_LOKI_TOP=/,/^sys.exit(0 if n else 1)'"'"'/p" scripts/lab-probe.sh); printf "%s" "$REMOTE_LOKI_TOP"' > "$T/prog.py"
check "the embedded program was extracted" "$(wc -c < "$T/prog.py" | awk '{print ($1>500)}')" 1

cat > "$T/fake.py" <<'PY'
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
MODE = sys.argv[1]
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path.startswith("/loki/api/v1/query_range"):
            n = 3 if MODE == "cap" else 2
            vals = [["1", "boom 12345 fake_GHIJKLMNOPQRSTUVWXYZ1234567890123456"]] + [["2", "retry 7 failed"]] * (n - 1)
            res = [{"stream": {}, "values": vals}] if MODE != "empty" else []
        else:
            res = [{"metric": {"host": "a", "unit": "u.service", "level": "warning"}, "value": [0, "5"]}, {"metric": {"host": "b", "unit": "v", "level": "err"}, "value": [0, "40"]}] if MODE != "empty" else []
        if MODE == "error":
            self.send_response(500); self.end_headers(); return
        b = json.dumps({"status": "success", "data": {"result": res}}).encode()
        self.send_response(200); self.end_headers(); self.wfile.write(b)
HTTPServer(("127.0.0.1", int(sys.argv[2])), H).serve_forever()
PY

run() { # mode port args...
  python3 "$T/fake.py" "$1" "$2" & SRV=$!; sleep 0.5
  sed "s#127.0.0.1:3100#127.0.0.1:$2#" "$T/prog.py" > "$T/p$2.py"
  OUT="$(python3 "$T/p$2.py" "${@:3}" 2>&1)"; RC=$?; kill $SRV 2>/dev/null; wait $SRV 2>/dev/null
}

run ok 18101 24 -;      check "series mode exits 0" "$RC" 0
check "series mode sorts largest first" "$(head -1 <<<"$OUT" | grep -c '^b ')" 1
check "series mode says what it read" "$(grep -c '^probe loki_top: read 2 series in the last 24 hours, 30 shown at most, total 45 lines$' <<<"$OUT")" 1

run ok 18102 24 web;    check "line mode exits 0" "$RC" 0
check "line mode masks the number" "$(grep -c 'retry N failed' <<<"$OUT")" 1
check "a token-shaped string is redacted before its digits are masked" "$(grep -c 'GHIJKLMNOPQRSTUVWXYZ' <<<"$OUT")" 0
check "line mode says the whole window was read" "$(grep -c 'whole window read' <<<"$OUT")" 1

run empty 18103 24 -;   check "series mode exits 1 on an empty read" "$RC" 1
run empty 18104 24 web; check "line mode exits 1 on an empty read" "$RC" 1
run error 18105 24 web; check "a Loki error exits non-zero" "$((RC>0))" 1

sed "s/CAP = 5000/CAP = 3/" "$T/prog.py" > "$T/cap.py"; sed -i "s#127.0.0.1:3100#127.0.0.1:18106#" "$T/cap.py"
python3 "$T/fake.py" cap 18106 & SRV=$!; sleep 0.5
OUT="$(python3 "$T/cap.py" 24 web 2>&1)"; kill $SRV 2>/dev/null
check "line mode reports a capped read" "$(grep -c 'CAPPED at 3' <<<"$OUT")" 1

printf '%s passed, %s failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ] && [ "$PASS" -gt 0 ]
