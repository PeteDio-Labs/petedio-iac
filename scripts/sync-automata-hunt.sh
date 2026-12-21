#!/usr/bin/env bash
# Copy the automata hunt's package from a petedio-workspace clone into the role that deploys it.
#
#   scripts/sync-automata-hunt.sh <path to petedio-workspace clone>
#
# The source of truth is automata-hunt/hunt/ in petedio-workspace. roles/automata-hunt/files/hunt/ is a copy,
# kept so the playbook needs no network read of a private repo. files/SOURCE names the commit
# the copy came from. Bash 3.2 compatible (the Mac runs it).
set -euo pipefail

src_repo="${1:-}"
if [ -z "$src_repo" ] || [ ! -d "$src_repo/automata-hunt/hunt" ]; then
  echo "::error::sync-automata-hunt: pass a petedio-workspace clone that holds automata-hunt/hunt" >&2
  exit 2
fi

dest="$(cd "$(dirname "$0")/.." && pwd)/ansible/roles/automata-hunt/files"
sha="$(git -C "$src_repo" rev-parse HEAD)"
if [ -n "$(git -C "$src_repo" status --porcelain -- automata-hunt/hunt)" ]; then
  echo "::error::sync-automata-hunt: automata-hunt/hunt has uncommitted changes; commit them so SOURCE names a real commit" >&2
  exit 1
fi

rm -rf "$dest/hunt"
mkdir -p "$dest/hunt"
n=0
for f in "$src_repo"/automata-hunt/hunt/*.py; do
  [ -e "$f" ] || continue  # an unmatched glob stays literal
  cp "$f" "$dest/hunt/"
  n=$((n + 1))
done
if [ "$n" -eq 0 ]; then
  echo "::error::sync-automata-hunt: copied 0 files from $src_repo/automata-hunt/hunt" >&2
  exit 1
fi
printf 'petedio-workspace %s automata-hunt/hunt (%d files)\n' "$sha" "$n" > "$dest/SOURCE"
echo "sync-automata-hunt: copied $n files from $sha into $dest"
