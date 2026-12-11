#!/usr/bin/env bash
# internal-callers.sh PREFIX OUTFILE — write {caller: token} for every internal key named
# PREFIX-<caller> that keys.yml minted (kv/callers/internal/<PREFIX>-<caller>, field token).
#
# deploy-media-dash.sh (PREFIX tracerr) and deploy-search.sh (PREFIX search) call this and let
# the result win over a legacy token_<caller> field, so a caller moves to the key manager by
# adding it to secrets/callers.yml `internals` and running keys.yml. PET-978.
#
# The tokens go to OUTFILE (mode 600) and never to the terminal or argv. The script prints the
# caller names it read and how many Vault entries it looked at, and exits non-zero on a Vault
# error or an entry with no token. An empty prefix match is a result, not an error: it prints 0.
# Bash 3.2 compatible: the Mac runs this.
set -euo pipefail
die() { echo "internal-callers: $*" >&2; exit 1; }
[ $# -eq 2 ] || die "usage: internal-callers.sh PREFIX OUTFILE"
PREFIX="$1"; OUT="$2"
# The directory itself holds no secret, so it carries no register entry. A trailing template
# keeps secrets-register.py from reading it as a path that needs an owner.
ROOT="kv/callers/internal/${NONE:-}"
[[ "$PREFIX" =~ ^[a-z][a-z0-9-]{1,20}$ ]] || die "PREFIX must match ^[a-z][a-z0-9-]{1,20}$"
for t in vault jq; do command -v "$t" >/dev/null || die "$t not in PATH."; done

umask 077
trap 'rm -f "$OUT.one" "$OUT.new" "$OUT.err"' EXIT
rc=0
listing="$(vault kv list -format=json "$ROOT" 2>"$OUT.err")" || rc=$?
if [ "$rc" -eq 2 ] && { [ "$(printf '%s' "$listing" | tr -d '[:space:]')" = '{}' ] || grep -q "No value found" "$OUT.err"; }; then
  # An empty prefix: JSON mode prints {} on stdout, table mode says "No value found" on stderr,
  # and both exit 2. A 403 or a sealed Vault also exits 2 but prints neither.
  listing='[]'
elif [ "$rc" -ne 0 ]; then
  # Exit 2 also covers a 403 and a sealed Vault, so only the message above counts as empty.
  die "vault kv list $ROOT failed (exit $rc): $(tr '\n' ' ' <"$OUT.err" | cut -c1-200)"
fi
names_out="$(printf '%s' "$listing" | jq -r '.[] | select(endswith("/") | not)')" \
  || die "$ROOT listing is not a JSON array of names."
echo '{}' >"$OUT"
seen=0; read_n=0; names=""
while IFS= read -r n; do
  [ -n "$n" ] || continue
  seen=$((seen + 1))
  case "$n" in "$PREFIX"-*) ;; *) continue ;; esac
  caller="${n#"$PREFIX"-}"
  [[ "$caller" =~ ^[a-z0-9][a-z0-9-]*$ ]] || die "entry $n gives caller name '$caller', outside ^[a-z0-9][a-z0-9-]*\$"
  token="$(vault kv get -field=token "kv/callers/internal/$n")" || die "could not read kv/callers/internal/$n."
  [ -n "$token" ] || die "kv/callers/internal/$n has an empty token."
  # The token reaches jq on stdin, so it never appears in argv.
  printf '%s' "$token" | jq -Rs --arg c "$caller" '{($c): .}' >"$OUT.one"
  jq -s 'add' "$OUT" "$OUT.one" >"$OUT.new" && mv "$OUT.new" "$OUT"
  rm -f "$OUT.one"
  read_n=$((read_n + 1)); names="$names $caller"
done <<EOF2
$names_out
EOF2
echo "  internal callers ($PREFIX): read $read_n of $seen entries under $ROOT:${names:- none}"
