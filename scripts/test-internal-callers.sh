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
ok() { n=$((n + 1)); }

# 1. only the prefix's entries are read, and the output holds their tokens
FAKE_LIST='["llm-gateway-shared","search-claude","tracerr-lab-agent","tracerr-pete-bot"]' \
  "$HERE/internal-callers.sh" tracerr "$T/o1.json" >"$T/log1"
[ "$(jq -r '."pete-bot"' "$T/o1.json")" = aaa111 ] && [ "$(jq -r '."lab-agent"' "$T/o1.json")" = bbb222 ] && [ "$(jq 'length' "$T/o1.json")" = 2 ]; ok
# 2. the log names callers and counts, and never a token
grep -q "read 2 of 4 entries" "$T/log1" && ! grep -Eq 'aaa111|bbb222|ccc333' "$T/log1"; ok
# 3. no match is a result: an empty map and a count of zero
FAKE_LIST='["search-claude"]' "$HERE/internal-callers.sh" tracerr "$T/o3.json" >"$T/log3"
[ "$(jq 'length' "$T/o3.json")" = 0 ] && grep -q "read 0 of 1 entries" "$T/log3"; ok
# 4. an empty prefix (Vault exits 2) is an empty map
FAKE_RC=2 FAKE_ERR="No value found at kv/metadata/callers/internal" "$HERE/internal-callers.sh" search "$T/o4.json" >/dev/null
[ "$(jq 'length' "$T/o4.json")" = 0 ]; ok
# 5. a Vault failure and an empty token both fail the script
if FAKE_RC=1 "$HERE/internal-callers.sh" search "$T/o5.json" 2>/dev/null; then echo "FAIL: vault error passed"; exit 1; fi; ok
if FAKE_LIST='["tracerr-empty"]' "$HERE/internal-callers.sh" tracerr "$T/o6.json" 2>/dev/null; then echo "FAIL: empty token passed"; exit 1; fi; ok
# 5b. exit 2 with a permission error is a failure, not an empty prefix
if FAKE_RC=2 FAKE_ERR="Error listing: permission denied (403)" "$HERE/internal-callers.sh" search "$T/o7.json" 2>/dev/null; then echo "FAIL: 403 read as empty"; exit 1; fi; ok
# 5c. a listing that is not a JSON array fails
if FAKE_LIST='Vault banner' "$HERE/internal-callers.sh" search "$T/o8.json" 2>/dev/null; then echo "FAIL: junk listing passed"; exit 1; fi; ok
# 5d. a failed run leaves no token temp files behind
ls "$T"/o*.json.one "$T"/o*.json.new 2>/dev/null | grep -q . && { echo "FAIL: temp token file left"; exit 1; }; ok
# 6. the output file is private
[ "$(stat -c %a "$T/o1.json" 2>/dev/null || stat -f %Lp "$T/o1.json")" = 600 ]; ok
echo "test-internal-callers: $n of 10 checks passed"
[ "$n" -eq 10 ]
