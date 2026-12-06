#!/usr/bin/env bash
# test-internal-callers.sh: run internal-callers.sh against a fake `vault` on PATH. No network.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
mkdir "$T/bin"
cat >"$T/bin/vault" <<'FAKE'
#!/usr/bin/env bash
# fake vault: kv list prints $FAKE_LIST (exit $FAKE_RC); kv get -field=token <path> prints $FAKE_DIR/<last path part>
if [ "$1 $2" = "kv list" ]; then
  [ -n "${FAKE_ERR:-}" ] && echo "$FAKE_ERR" >&2
  [ -n "${FAKE_OUT:-}" ] && echo "$FAKE_OUT"
  [ "${FAKE_RC:-0}" -eq 0 ] && echo "$FAKE_LIST"; exit "${FAKE_RC:-0}"
fi
if [ "$1 $2" = "kv get" ]; then
  f="$FAKE_DIR/${4##*/}"; [ -f "$f" ] || exit 2; cat "$f"; exit 0
fi
exit 9
FAKE
chmod +x "$T/bin/vault"
export PATH="$T/bin:$PATH" FAKE_DIR="$T/kv"; mkdir "$T/kv"
printf 'aaa111' >"$T/kv/tracerr-pete-bot"; printf 'bbb222' >"$T/kv/tracerr-lab-agent"
printf 'ccc333' >"$T/kv/search-claude";     printf '' >"$T/kv/tracerr-empty"
n=0
fail() { echo "FAIL: $1"; exit 1; }
pass() { n=$((n + 1)); }
# expect <description> <command...>: the command must succeed.
expect() { local d="$1"; shift; if "$@"; then pass; else fail "$d"; fi; }
# refuse <description> <command...>: the command must fail.
refuse() { local d="$1"; shift; if "$@" 2>/dev/null; then fail "$d"; else pass; fi; }
jqeq() { [ "$(jq -r "$1" "$2")" = "$3" ]; }
nolog() { ! grep -Eq 'aaa111|bbb222|ccc333' "$1"; }

# 1. only the prefix's entries are read, and the output holds their tokens
FAKE_LIST='["llm-gateway-shared","search-claude","tracerr-lab-agent","tracerr-pete-bot"]' \
  "$HERE/internal-callers.sh" tracerr "$T/o1.json" >"$T/log1"
expect "pete-bot token missing" jqeq '."pete-bot"' "$T/o1.json" aaa111
expect "lab-agent token missing" jqeq '."lab-agent"' "$T/o1.json" bbb222
expect "wrong caller count" jqeq 'length' "$T/o1.json" 2
# 2. the log names callers and counts, and never a token
expect "log lacks the count" grep -q "read 2 of 4 entries" "$T/log1"
expect "a token reached the log" nolog "$T/log1"
# 3. no match is a result: an empty map and a count of zero
FAKE_LIST='["search-claude"]' "$HERE/internal-callers.sh" tracerr "$T/o3.json" >"$T/log3"
expect "no-match map not empty" jqeq 'length' "$T/o3.json" 0
expect "no-match count missing" grep -q "read 0 of 1 entries" "$T/log3"
# 4. an empty prefix is an empty map, in both shapes Vault uses: {} on stdout, or the message on stderr
FAKE_RC=2 FAKE_OUT='{}' "$HERE/internal-callers.sh" search "$T/o4.json" >/dev/null
expect "JSON empty prefix not empty" jqeq 'length' "$T/o4.json" 0
FAKE_RC=2 FAKE_ERR="No value found at that path" "$HERE/internal-callers.sh" search "$T/o4b.json" >/dev/null
expect "table empty prefix not empty" jqeq 'length' "$T/o4b.json" 0
# 5. a Vault failure, an empty token, a 403 that exits 2, and junk output all fail
refuse "vault error passed" env FAKE_RC=1 "$HERE/internal-callers.sh" search "$T/o5.json"
refuse "empty token passed" env FAKE_LIST='["tracerr-empty"]' "$HERE/internal-callers.sh" tracerr "$T/o6.json"
refuse "403 read as empty" env FAKE_RC=2 FAKE_ERR="Error listing: permission denied (403)" "$HERE/internal-callers.sh" search "$T/o7.json"
refuse "junk listing passed" env FAKE_LIST='Vault banner' "$HERE/internal-callers.sh" search "$T/o8.json"
# 6. a failed run leaves no token temp files behind
nofiles() { ! ls "$T"/o*.json.one "$T"/o*.json.new >/dev/null 2>&1; }
expect "temp token file left behind" nofiles
# 7. the output file is private
expect "output file is not mode 600" test "$(stat -c %a "$T/o1.json" 2>/dev/null || stat -f %Lp "$T/o1.json")" = 600
echo "test-internal-callers: $n of 15 checks passed"
[ "$n" -eq 15 ]
