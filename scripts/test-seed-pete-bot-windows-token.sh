#!/usr/bin/env bash
# test-seed-pete-bot-windows-token.sh — runs the seed script against stub curl and vault commands.
# It proves the script refuses a token that reaches more than petedio-iac, and accepts one repository.
set -euo pipefail
umask 077
HERE="$(cd "$(dirname "$0")" && pwd)"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
mkdir "$T/bin"
cat > "$T/bin/curl" <<'S'
#!/usr/bin/env bash
out=""; code=0; args=("$@")
for ((i=0;i<${#args[@]};i++)); do case "${args[$i]}" in -o) out="${args[$((i+1))]}";; -w) code=1;; esac; done
cat >/dev/null || true
case "${args[*]}" in
  *user/repos*) printf '%s' "$STUB_REPOS" > "$out" ;;
  *) [ -n "$out" ] && [ "$out" != /dev/null ] && : > "$out"; true ;;
esac
[ "$code" = 1 ] && printf 200
exit 0
S
cat > "$T/bin/vault" <<'S'
#!/usr/bin/env bash
case "$1 $2" in
  "kv get") if [ "${3:-}" = -format=json ]; then echo '{"data":{"data":{"a":1}}}'; else cat "$STUB_STORE" 2>/dev/null || true; fi ;;
  "kv patch") cat > "$STUB_STORE"; echo '{"data":{"data":{"a":1,"windows_token":1}}}' > /dev/null ;;
esac
exit 0
S
chmod +x "$T/bin/curl" "$T/bin/vault"
printf 'github_pat_%s' "$(printf 'a%.0s' $(seq 1 60))" > "$T/key"
export PATH="$T/bin:$PATH" VAULT_TOKEN=stub STUB_STORE="$T/store"
fail=0
check(){ if [ "$1" = "$2" ]; then echo "ok   $3"; else echo "FAIL $3"; fail=1; fi; }
# kv get -field=windows_token must echo the value; the stub store holds what was patched.
export STUB_REPOS='[{"full_name":"PeteDio-Labs/petedio-iac"},{"full_name":"PeteDio-Labs/petedio-search"}]'
set +e; "$HERE/seed-pete-bot-windows-token.sh" "$T/key" >"$T/out" 2>&1; rc=$?; set -e
check "$([ $rc -ne 0 ] && echo refused)" refused "a token that reaches two repositories is refused"
check "$([ -e "$T/store" ] && echo wrote || echo none)" none "nothing is written for the refused token"
export STUB_REPOS='[]'
set +e; "$HERE/seed-pete-bot-windows-token.sh" "$T/key" >"$T/out" 2>&1; rc=$?; set -e
check "$([ $rc -ne 0 ] && echo refused)" refused "a token that reaches no repository is refused"
export STUB_REPOS='[{"full_name":"PeteDio-Labs/petedio-iac"}]'
set +e; "$HERE/seed-pete-bot-windows-token.sh" "$T/key" >"$T/out" 2>&1; rc=$?; set -e
check "$(grep -c 'reaches only PeteDio-Labs/petedio-iac' "$T/out")" 1 "one repository passes the scope check (exit $rc)"
check "$(grep -c github_pat_ "$T/out" || true)" 0 "the key never appears in the output"
exit $fail
