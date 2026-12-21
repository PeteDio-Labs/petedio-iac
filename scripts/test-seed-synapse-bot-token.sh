#!/usr/bin/env bash
# test-seed-synapse-bot-token.sh: drive scripts/seed-synapse-bot-token.sh against a fake `vault`.
# No network, no credentials. Runs in keys-check.yml and, with TEST_BASH=/bin/bash, in bash32.yml.
#
# What it proves, per case:
#   - a first run creates the path with check-and-set 0 and reads it back;
#   - the same token again changes nothing, a different one without --rotate stops with exit 3;
#   - --rotate replaces the token and keeps every other field, and refuses the stored token;
#   - a soft-deleted version, a path whose data this token cannot read, a refused write
#     (check-and-set conflict) and a bad token shape each stop the script non-zero;
#   - the fake token never appears in any argument the fake vault received, in the output, or
#     under `bash -x`.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$HERE/seed-synapse-bot-token.sh"
BASH_UNDER_TEST="${TEST_BASH:-bash}"
[ -f "$SCRIPT" ] || { echo "test-seed-synapse-bot-token: no script at $SCRIPT"; exit 2; }
command -v jq >/dev/null || { echo "test-seed-synapse-bot-token: jq is required"; exit 2; }

W="$(mktemp -d)"
trap 'rm -rf "$W"' EXIT
mkdir -p "$W/bin"
# The fakes are built from parts so that no literal in this file looks like a Discord bot token
# (GitHub push protection refuses one, and so would a reader of the diff).
ID_PART="MTEy""MzQ1Njc4""OTAxMjM0""NTY3OA"
T1="${ID_PART}.G""abcDE.""abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"
T2="${ID_PART}.G""zzzZZ.""zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"

# The fake vault keeps one record in $FAKE_DIR/rec.json: {"version":N,"data":{...},"deleted":bool}.
# FAKE_MODE: deny_data (get 403, metadata ok), conflict (put fails).
cat > "$W/bin/vault" <<'SH'
#!/usr/bin/env bash
printf 'vault %s\n' "$*" >> "$FAKE_ARGS_LOG"
rec="$FAKE_DIR/rec.json"
case "$1 $2" in
  "token lookup") exit 0 ;;
  "kv get")
    [ "${FAKE_MODE:-}" = deny_data ] && { echo "Error reading kv/services/synapse-bot: Error making API request. Code: 403. permission denied" >&2; exit 2; }
    [ -f "$rec" ] || { echo "No value found at kv/data/services/synapse-bot" >&2; exit 2; }
    if [ "$3" = "-format=json" ]; then
      jq '{data:{data:(if .deleted then null else .data end),metadata:{version:.version,deletion_time:(if .deleted then "2026-01-01T00:00:00Z" else "" end)}}}' "$rec"
    else
      f="${3#-field=}"; jq -er --arg f "$f" '.data[$f]' "$rec"
    fi ;;
  "kv metadata")
    [ "${FAKE_MODE:-}" = deny_data ] && exit 0
    [ -f "$rec" ] && exit 0
    echo "No value found at kv/metadata/services/synapse-bot" >&2; exit 2 ;;
  "kv put")
    [ "${FAKE_MODE:-}" = conflict ] && { echo "check-and-set parameter did not match the current version" >&2; exit 2; }
    cas="${3#-cas=}"
    cur=0; [ -f "$rec" ] && cur="$(jq -r .version "$rec")"
    [ "$cas" = "$cur" ] || { echo "cas mismatch" >&2; exit 2; }
    file="${5#@}"
    jq -n --argjson v "$((cur + 1))" --slurpfile d "$file" '{version:$v,data:$d[0],deleted:false}' > "$rec" ;;
  *) echo "unexpected: $*" >&2; exit 1 ;;
esac
SH
chmod +x "$W/bin/vault"

pass=0; fail=0
ok(){ pass=$((pass + 1)); printf '  ok   %s\n' "$1"; }
bad(){ fail=$((fail + 1)); printf '  FAIL %s\n' "$1"; }

# run <name> <expected exit> <token> [extra env as VAR=val ...] -- [script args]
RUN_OUT=""
run() {
  local name="$1" want="$2" tok="$3"; shift 3
  local envs=()
  while [ "$1" != "--" ]; do envs+=("$1"); shift; done
  shift
  RUN_OUT="$(printf '%s\n' "$tok" | env PATH="$W/bin:$PATH" VAULT_TOKEN=fake FAKE_DIR="$W" FAKE_ARGS_LOG="$W/args.log" \
    VAULT_ADDR=http://127.0.0.1:1 ${envs[@]+"${envs[@]}"} "$BASH_UNDER_TEST" "$SCRIPT" "$@" 2>&1)"
  local got=$?
  if [ "$got" = "$want" ]; then ok "$name (exit $got)"; else bad "$name: wanted exit $want, got $got"; printf '%s\n' "$RUN_OUT" | head -5; fi
}
field() { jq -r --arg f "$1" '.data[$f] // ""' "$W/rec.json"; }
version() { jq -r .version "$W/rec.json"; }

echo "create, keep, refuse, rotate"
rm -f "$W/rec.json"; : > "$W/args.log"
run "first run creates the path" 0 "$T1" -- 
[ "$(field bot_token)" = "$T1" ] && [ "$(version)" = 1 ] && ok "stored at version 1" || bad "stored value or version wrong"
run "same token again changes nothing" 0 "$T1" --
[ "$(version)" = 1 ] && ok "version still 1" || bad "version moved"
run "a different token without --rotate stops" 3 "$T2" --
[ "$(field bot_token)" = "$T1" ] && ok "stored token kept" || bad "stored token changed"
jq '.data.note="keepme"' "$W/rec.json" > "$W/rec.tmp" && mv "$W/rec.tmp" "$W/rec.json"
run "--rotate with the stored token is refused" 1 "$T1" -- --rotate
run "--rotate replaces the token" 0 "$T2" -- --rotate
[ "$(field bot_token)" = "$T2" ] && [ "$(field note)" = keepme ] && [ "$(version)" = 2 ] && ok "token replaced, other field kept, version 2" || bad "rotation lost a field or a version"

echo "refusals"
run "a short token" 1 "short.x.y" -- --rotate
run "a token with a space" 1 "a b.c.d" -- --rotate
jq '.deleted=true' "$W/rec.json" > "$W/rec.tmp" && mv "$W/rec.tmp" "$W/rec.json"
run "a soft-deleted current version" 1 "$T1" -- --rotate
case "$RUN_OUT" in *soft-deleted*) ok "says soft-deleted" ;; *) bad "no soft-delete message" ;; esac
jq '.deleted=false' "$W/rec.json" > "$W/rec.tmp" && mv "$W/rec.tmp" "$W/rec.json"
run "data this token cannot read" 1 "$T1" FAKE_MODE=deny_data -- --rotate
case "$RUN_OUT" in *"cannot read its data"*) ok "says it cannot read the data" ;; *) bad "no policy message" ;; esac
run "a refused write (conflict)" 1 "$T1" FAKE_MODE=conflict -- --rotate
case "$RUN_OUT" in *"write was refused"*) ok "says the write was refused" ;; *) bad "no conflict message" ;; esac

echo "the token stays out of sight"
rm -f "$W/rec.json"; : > "$W/args.log"
run "a clean create for the leak checks" 0 "$T1" --
if grep -q "MTEy" "$W/args.log"; then bad "the token reached a vault argument"; else ok "no vault argument holds the token"; fi
if printf '%s' "$RUN_OUT" | grep -q "MTEy"; then bad "the output holds the token"; else ok "the output holds no part of the token"; fi
TRACE="$(printf '%s\n' "$T2" | env PATH="$W/bin:$PATH" VAULT_TOKEN=fake FAKE_DIR="$W" FAKE_ARGS_LOG="$W/args.log" VAULT_ADDR=http://127.0.0.1:1 "$BASH_UNDER_TEST" -x "$SCRIPT" --rotate 2>&1)"
if printf '%s' "$TRACE" | grep -q "MTEy"; then bad "bash -x printed the token"; else ok "bash -x printed no part of the token"; fi

echo
echo "test-seed-synapse-bot-token: $pass passed, $fail failed."
[ "$fail" -eq 0 ] && [ "$pass" -gt 0 ]
