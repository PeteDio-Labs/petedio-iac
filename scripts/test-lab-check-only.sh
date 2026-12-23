#!/usr/bin/env bash
# test-lab-check-only: lab-action.sh refuses an apply of a check-only playbook before it signs anything,
# including in the run job, which passes playbook_check for an apply (PET-893). Offline.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
ran=0 failed=0
# expect <label> <yes|no refused> <env and args...>
expect() {
  local label="$1" want="$2" out got=no; shift 2
  out="$(env -i PATH="$PATH" HOME="$(mktemp -d)" "$@" 2>&1)"
  grep -q "is check only" <<<"$out" && got=yes
  ran=$((ran + 1))
  if [ "$got" = "$want" ]; then echo "ok   $label"; else echo "FAIL $label: $out"; failed=$((failed + 1)); fi
}
names="$(sed -e 's/#.*//' -e 's/[[:space:]]//g' scripts/lab-check-only.txt | grep .)"
[ -n "$names" ] || { echo "FAIL: scripts/lab-check-only.txt names nothing, so nothing was examined"; exit 1; }
for n in $names; do
  expect "$n: apply job refused" yes scripts/lab-action.sh playbook_apply "$n"
  expect "$n: run job of an apply refused" yes LAB_REQUESTED=playbook_apply scripts/lab-action.sh playbook_check "$n"
  expect "$n: check not refused" no LAB_REQUESTED=playbook_check scripts/lab-action.sh playbook_check "$n"
done
expect "another playbook: apply not refused" no scripts/lab-action.sh playbook_apply base/apt-hygiene.yml
ran=$((ran + 1))
# shellcheck disable=SC2016 # a literal workflow expression
if grep -qF 'LAB_REQUESTED: ${{ inputs.action }}' .github/workflows/lab-action.yml; then echo "ok   lab-action.yml passes LAB_REQUESTED"; else echo "FAIL lab-action.yml does not pass LAB_REQUESTED"; failed=$((failed + 1)); fi
echo "test-lab-check-only: $ran cases, $failed failed"
[ "$failed" -eq 0 ]
