#!/usr/bin/env bash
# test-seed-vault-oidc.sh: drive scripts/seed-vault-oidc.sh against a fake vault. No network, no
# credentials. Runs in keys-check.yml.
#
#   - env mode builds the JSON and hands it to `vault write auth/oidc/config -` on stdin;
#   - a failed Authentik call (nothing listens on the URL) stops the script before any write;
#   - the client secret appears in no command's arguments.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$HERE/seed-vault-oidc.sh"
[ -f "$SCRIPT" ] || { echo "test-seed-vault-oidc: no script at $SCRIPT"; exit 2; }
W="$(mktemp -d)"; trap 'rm -rf "$W"' EXIT
mkdir -p "$W/bin"
SECRET=FAKESECRET0123456789

cat > "$W/bin/vault" <<'SH'
#!/usr/bin/env bash
printf 'vault %s\n' "$*" >> "$FAKE_ARGS_LOG"
case "$1 $2" in
  "token lookup") exit 0 ;;
  "auth list") echo '{"oidc/":{}}' ;;
  "read -format=json")
    case "$3" in
      auth/oidc/role/pedro) echo '{}' ;;
      auth/oidc/config) echo '{"data":{"oidc_discovery_url":"u","oidc_client_id":"id","default_role":"pedro"}}' ;;
    esac ;;
  "write auth/oidc/config") cat > "$FAKE_DIR/written" ;;
  "kv get") echo "${FAKE_AK_TOKEN:-}" ;;
  *) echo "unexpected vault $*" >&2; exit 1 ;;
esac
SH
chmod +x "$W/bin/vault"

pass=0 fail=0 n=0
run() {  # <want> <label> [VAR=value ...]
  want="$1"; label="$2"; shift 2; n=$((n + 1))
  rm -f "$W/written"; : > "$W/args.log"
  got=stop
  if out="$(env "$@" PATH="$W/bin:$PATH" FAKE_DIR="$W" FAKE_ARGS_LOG="$W/args.log" VAULT_TOKEN=fake "${TEST_BASH:-bash}" "$SCRIPT" 2>&1)"; then got=pass; fi
  problem=""
  [ "$got" = "$want" ] || problem="got $got, want $want"
  grep -q "$SECRET" "$W/args.log" && problem="$problem; secret in arguments"
  case "$out" in *"$SECRET"*) problem="$problem; secret printed" ;; esac
  if [ "$want" = pass ]; then
    python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["oidc_client_secret"]==sys.argv[2] and d["default_role"]=="pedro" and d["oidc_discovery_url"].endswith("/application/o/vault/")' "$W/written" "$SECRET" 2>/dev/null \
      || problem="$problem; wrong or missing JSON on stdin"
  else
    [ ! -e "$W/written" ] || problem="$problem; wrote auth/oidc/config on a failure"
  fi
  if [ -n "$problem" ]; then fail=$((fail + 1)); echo "FAIL: $label: $problem"; echo "$out" | sed 's/^/    /'; else pass=$((pass + 1)); fi
}

run pass "env client" VAULT_OIDC_CLIENT_ID=id VAULT_OIDC_CLIENT_SECRET="$SECRET"
run stop "no api token in Vault"
run stop "authentik unreachable" FAKE_AK_TOKEN=tok AUTHENTIK_URL=http://127.0.0.1:9

# --- Existing provider: the redirect URI PATCH (PET-947), against a fake Authentik ---------------
cat > "$W/fake-authentik.py" <<'PY'
import json, http.server, os, sys
state = {"uris": json.loads(os.environ["FAKE_URIS"]), "patches": 0, "fail": os.environ.get("FAKE_FAIL") == "1"}
class H(http.server.BaseHTTPRequestHandler):
    def _send(self, code, obj):
        b = json.dumps(obj).encode(); self.send_response(code)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def _provider(self):
        return {"client_id": "id", "client_secret": os.environ["FAKE_SECRET"],
                "redirect_uris": [{"matching_mode": "strict", "url": u} for u in state["uris"]]}
    def do_GET(self):
        if "version" in self.path: self._send(200, {"version_current": "2025.8.1"})
        elif "applications" in self.path: self._send(200, {"results": [{"provider": 7}]})
        else: self._send(200, self._provider())
    def do_PATCH(self):
        state["patches"] += 1
        if state["fail"]: self._send(500, {"detail": "boom"}); return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        state["uris"] = [r["url"] for r in body["redirect_uris"]]
        self._send(200, self._provider())
    def log_message(self, *a): pass
srv = http.server.HTTPServer(("127.0.0.1", 0), H)
open(sys.argv[1], "w").write(str(srv.server_port))
srv.serve_forever()
PY
pxy() {  # <label> <uris json> <fail 0|1> <want pass|stop> <want patches> <want uris json after>
  label="$1"; n=$((n + 1)); rm -f "$W/port" "$W/written"; : > "$W/args.log"
  FAKE_URIS="$2" FAKE_FAIL="$3" FAKE_SECRET="$SECRET" python3 "$W/fake-authentik.py" "$W/port" & srv=$!
  i=0; while [ ! -s "$W/port" ] && [ $i -lt 400 ]; do sleep 0.1; i=$((i + 1)); done
  [ -s "$W/port" ] || { fail=$((fail + 1)); echo "FAIL: $label: the fake Authentik did not start in 40 s"; kill "$srv" 2>/dev/null; return; }
  port="$(cat "$W/port")"
  got=stop
  if out="$(env FAKE_FAKE=1 FAKE_AK_TOKEN=tok AUTHENTIK_URL="http://127.0.0.1:$port" PATH="$W/bin:$PATH" FAKE_DIR="$W" FAKE_ARGS_LOG="$W/args.log" VAULT_TOKEN=fake "${TEST_BASH:-bash}" "$SCRIPT" 2>&1)"; then got=pass; fi
  after="$(python3 - "$port" <<'PY'
import json, sys, urllib.request
r = json.load(urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/api/v3/providers/oauth2/7/"))
print(json.dumps([u["url"] for u in r["redirect_uris"]], separators=(",", ":")))
PY
)"
  kill "$srv" 2>/dev/null; wait "$srv" 2>/dev/null
  problem=""
  [ "$got" = "$4" ] || problem="got $got, want $4"
  [ "$after" = "$6" ] || problem="$problem; uris after were $after, want $6"
  case "$out" in *"added $5 redirect"*) : ;; *) [ "$5" = 0 ] || problem="$problem; no 'added $5 redirect' line" ;; esac
  [ "$5" != 0 ] || case "$out" in *"added "*) problem="$problem; patched when nothing was missing" ;; esac
  if [ "$4" = stop ]; then [ ! -e "$W/written" ] || problem="$problem; wrote auth/oidc/config after a failed PATCH"; fi
  if [ -n "$problem" ]; then fail=$((fail + 1)); echo "FAIL: $label: $problem"; echo "$out" | sed 's/^/    /'; else pass=$((pass + 1)); fi
}
LAN='"https://192.168.50.223:8200/ui/vault/auth/oidc/oidc/callback"'
PUB='"https://secrets.pdlab.dev/ui/vault/auth/oidc/oidc/callback"'
CLI='"http://localhost:8250/oidc/callback"'
EXTRA='"https://example.test/keep-me"'
pxy "existing provider: adds the missing callbacks, keeps the rest" "[$LAN,$EXTRA]" 0 pass 2 "[$LAN,$EXTRA,$PUB,$CLI]"
pxy "second run: every callback present, no PATCH" "[$LAN,$PUB,$CLI]" 0 pass 0 "[$LAN,$PUB,$CLI]"
pxy "a failed PATCH stops before the Vault write" "[$LAN]" 1 stop 0 "[$LAN]"

echo "test-seed-vault-oidc: $pass of $n cases passed"
[ "$fail" = 0 ] && [ "$n" -gt 0 ]
