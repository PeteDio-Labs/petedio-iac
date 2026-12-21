#!/usr/bin/env bash
# test-seed-hippocampus-callers.sh: drive `seed-hippocampus-vault.sh add-callers` against a fake `vault`.
# No network, no credentials. It proves, per case:
#   - add-callers patches three fields with check-and-set on the version it read, and keeps the others;
#   - it stops when the path is missing, when any of the three fields exists, and when the patch conflicts;
#   - no token value reaches an argument the fake vault received, or the output.
# It prints how many cases ran, and exits non-zero when it ran none.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$HERE/seed-hippocampus-vault.sh"
[ -f "$SCRIPT" ] || { echo "test-seed-hippocampus-callers: no script at $SCRIPT"; exit 2; }
command -v jq >/dev/null || { echo "test-seed-hippocampus-callers: jq is required"; exit 2; }
W="$(mktemp -d)"; trap 'rm -rf "$W"' EXIT
mkdir -p "$W/bin"
cat > "$W/bin/vault" <<'SH'
#!/usr/bin/env bash
printf 'vault %s\n' "$*" >> "$FAKE_ARGS_LOG"
rec="$FAKE_DIR/rec.json"
case "$1 $2" in
  "token lookup") exit 0 ;;
  "kv get")
    [ -f "$rec" ] || { echo "No value found at kv/data/services/hippocampus" >&2; exit 2; }
    jq '{data:{data:.data,metadata:{version:.version}}}' "$rec" ;;
  "kv patch")
    [ "${FAKE_MODE:-}" = conflict ] && { echo "check-and-set parameter did not match" >&2; exit 2; }
    cas="${4#-cas=}"
    cur="$(jq -r .version "$rec")"
    [ "$cas" = "$cur" ] || { echo "cas mismatch" >&2; exit 2; }
    cat > "$FAKE_DIR/patch.json"
    jq --slurpfile p "$FAKE_DIR/patch.json" --argjson v "$((cur + 1))" '{version:$v,data:(.data + $p[0])}' "$rec" > "$rec.n" && mv "$rec.n" "$rec"
    jq '{data:{version:.version}}' "$rec" ;;
  *) echo "unexpected: $*" >&2; exit 1 ;;
esac
SH
chmod +x "$W/bin/vault"
pass=0; fail=0
ok(){ pass=$((pass + 1)); printf '  ok   %s\n' "$1"; }
bad(){ fail=$((fail + 1)); printf '  FAIL %s\n' "$1"; }
fresh() { : > "$W/args.log"; rm -f "$W/rec.json" "$W/patch.json"; [ -z "${1:-}" ] || printf '%s' "$1" > "$W/rec.json"; }
runit() { PATH="$W/bin:$PATH" VAULT_TOKEN=fake FAKE_DIR="$W" FAKE_ARGS_LOG="$W/args.log" FAKE_MODE="${1:-}" bash "$SCRIPT" add-callers 2>&1; }

fresh '{"version":4,"data":{"token_claude":"c","token_tidy":"t","token_search":"s"}}'
out="$(runit)"; rc=$?
[ "$rc" = 0 ] && ok "adds the callers" || bad "adds the callers (exit $rc: $out)"
[ "$(jq -r '.data|keys|join(",")' "$W/rec.json")" = "token_claude,token_codex,token_desk,token_qwen_code,token_search,token_tidy" ] && ok "keeps the other fields and adds three" || bad "fields: $(jq -c '.data|keys' "$W/rec.json")"
grep -q -- '-cas=4' "$W/args.log" && ok "check-and-set on the version it read" || bad "no -cas=4 in $(cat "$W/args.log")"
for f in token_desk token_codex token_qwen_code; do
  v="$(jq -r --arg f "$f" '.data[$f]' "$W/rec.json")"
  [ "${#v}" = 64 ] && ok "$f is 64 characters" || bad "$f length ${#v}"
  if grep -qF "$v" "$W/args.log" || printf '%s' "$out" | grep -qF "$v"; then bad "$f value leaked"; else ok "$f value not in args or output"; fi
done

fresh
runit >/dev/null; [ "$?" != 0 ] && ok "stops when the path is missing" || bad "missing path passed"
fresh '{"version":2,"data":{"token_claude":"c","token_codex":"x"}}'
runit >/dev/null; rc=$?
{ [ "$rc" != 0 ] && [ ! -f "$W/patch.json" ]; } && ok "stops when one field exists, and writes nothing" || bad "existing field (exit $rc)"
fresh '{"version":2,"data":{"token_claude":"c"}}'
runit conflict >/dev/null; [ "$?" != 0 ] && ok "stops on a check-and-set conflict" || bad "conflict passed"

echo "test-seed-hippocampus-callers: ran $((pass + fail)) checks; $pass passed, $fail failed"
[ $((pass + fail)) -gt 0 ] && [ "$fail" = 0 ]
