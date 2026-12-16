#!/usr/bin/env bash
# pin-code-ide-extensions.sh — pin the IDE's two extensions to a version and a sha256 (PET-1056).
#
# roles/code-ide refuses an extension with no pinned version or hash. This script reads each
# extension's current version from Open VSX, downloads its .vsix, hashes it and writes both into
# ansible/roles/code-ide/defaults/main.yml. Review the diff, then commit it.
#
#   ./scripts/pin-code-ide-extensions.sh
#
# To upgrade an extension later, set its version and sha256 to "" and run this again.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULTS="$SCRIPT_DIR/../ansible/roles/code-ide/defaults/main.yml"
die() { printf 'ABORT: %s\n' "$*" >&2; exit 1; }
for t in curl jq sha256sum; do command -v "$t" >/dev/null || die "$t not in PATH"; done
[ -f "$DEFAULTS" ] || die "$DEFAULTS not found"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
pinned=0
for id in formulahendry/code-runner continue/continue; do
  ns="${id%%/*}"; name="${id##*/}"
  ver="$(curl -fsS "https://open-vsx.org/api/$ns/$name" | jq -r '.version')"
  [ -n "$ver" ] && [ "$ver" != "null" ] || die "no version for $id from Open VSX"
  curl -fsSL -o "$TMP/$name.vsix" "https://open-vsx.org/api/$ns/$name/$ver/file/$ns.$name-$ver.vsix"
  sum="$(sha256sum "$TMP/$name.vsix" | cut -d' ' -f1)"
  [ "${#sum}" -eq 64 ] || die "bad hash for $id"
  line="  - { namespace: $ns, name: $name, version: \"$ver\", sha256: \"$sum\" }"
  grep -q "namespace: $ns, name: $name," "$DEFAULTS" || die "$id has no line in $DEFAULTS"
  sed -i.bak "s|^  - { namespace: $ns, name: $name,.*|$line|" "$DEFAULTS" && rm -f "$DEFAULTS.bak"
  echo "pinned $id $ver $sum"
  pinned=$((pinned + 1))
done
[ "$pinned" -eq 2 ] || die "pinned $pinned of 2 extensions"
echo "pinned 2 of 2 extensions in $DEFAULTS. Review the diff and commit it."
