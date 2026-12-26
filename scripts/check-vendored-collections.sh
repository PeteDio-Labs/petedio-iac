#!/usr/bin/env bash
# Checks ansible/vendor/: every copy matches SHA256SUMS, and SHA256SUMS and
# ansible/requirements.yml each name exactly the copies on disk. Exits non-zero on any gap.
set -euo pipefail
cd "$(dirname "$0")/../ansible"

files=$(cd vendor && find . -maxdepth 1 -name '*.tar.gz' | sed 's|^\./||' | LC_ALL=C sort)
[ -n "$files" ] || { echo "FAIL: vendor/ holds no collection files"; exit 1; }
summed=$(awk '{print $2}' vendor/SHA256SUMS | LC_ALL=C sort)
listed=$(sed -n 's|^ *- name: vendor/||p' requirements.yml | LC_ALL=C sort)

[ "$files" = "$summed" ] || { echo "FAIL: vendor/SHA256SUMS doesn't match the files in vendor/"; exit 1; }
[ "$files" = "$listed" ] || { echo "FAIL: requirements.yml doesn't match the files in vendor/"; exit 1; }
if grep -E '^ *- name:' requirements.yml | grep -qv 'name: vendor/'; then
  echo "FAIL: requirements.yml names a collection that isn't in vendor/"; exit 1
fi
(cd vendor && sha256sum -c SHA256SUMS)
echo "Checked $(printf '%s\n' "$files" | wc -l | tr -d ' ') vendored collections."
