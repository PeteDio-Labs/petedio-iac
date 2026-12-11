#!/usr/bin/env bash
# Drive the deploy step of .github/workflows/rotate-secret.yml against a fake GitHub API (PET-1026).
# The step's script is read out of the workflow file, so this tests what ships. No network.
#
# Run: bash scripts/test-rotate-secret-deploys.sh
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
ran=0 failed=0

python3 - "$ROOT/.github/workflows/rotate-secret.yml" > "$WORK/step.sh" <<'PY'
import sys, yaml
steps = yaml.safe_load(open(sys.argv[1]))["jobs"]["deploy"]["steps"]
print(next(s["run"] for s in steps if s["name"] == "Dispatch each deploy and wait for it"))
PY
[ -s "$WORK/step.sh" ] || { echo "FAIL could not read the deploy step from the workflow"; exit 1; }

# Fakes: sleep returns at once, and curl answers from $SCENARIO and logs each call.
mkdir -p "$WORK/bin"
printf '#!/usr/bin/env bash\nexit 0\n' > "$WORK/bin/sleep"
cat > "$WORK/bin/curl" <<'FAKE'
#!/usr/bin/env bash
url="" out="" method=GET
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift ;;
    -X) method="$2"; shift ;;
    -H|--max-time|-d) shift ;;
    http*) url="$1" ;;
  esac
  shift
done
echo "$method ${url#https://api.github.com/repos/o/r/actions/}" >> "$LOG"
wf="$(printf '%s' "$url" | sed -n 's#.*/workflows/\([^/]*\)/.*#\1#p')"
case "$method $url" in
  POST*dispatches)
    case " $FAIL_DISPATCH " in *" $wf "*) exit 22 ;; esac
    case " $NO_RUN " in *" $wf "*) exit 0 ;; esac
    # The run this dispatch started. OTHER_RUN adds an unrelated run of the same workflow, which
    # a search by time would find first; it ends as $OTHER_VERDICT.
    n="$(printf '%s' "$wf" | cksum | cut -c1-6)"
    echo "$wf" > "$STATE/$n"
    case " $OTHER_RUN " in *" $wf "*) echo other > "$STATE/999" ;; esac
    echo "{\"workflow_run_id\":$n,\"run_url\":\"u\",\"html_url\":\"h\"}" ;;
  GET*/runs\?*)
    echo "{\"workflow_runs\":[{\"id\":999}]}" ;;
  GET*/runs/*)
    wf="$(cat "$STATE/${url##*/}")"
    [ "$wf" = other ] && { echo "{\"status\":\"completed\",\"conclusion\":\"$OTHER_VERDICT\"}"; exit 0; }
    verdict=success
    case " $FAIL_RUN " in *" $wf "*) verdict=failure ;; esac
    case " $REJECT_RUN " in *" $wf "*) verdict=cancelled ;; esac
    case " $HANG_RUN " in *" $wf "*) echo '{"status":"waiting","conclusion":null}'; exit 0 ;; esac
    echo "{\"status\":\"completed\",\"conclusion\":\"$verdict\"}" ;;
esac
FAKE
chmod +x "$WORK/bin/sleep" "$WORK/bin/curl"

run() { # run <deploys> [VAR=value ...]; sets $code, $out, $calls
  : > "$WORK/log"; rm -rf "$WORK/state"; mkdir -p "$WORK/state"; : > "$WORK/summary"
  local deploys="$1"; shift
  out="$(env PATH="$WORK/bin:$PATH" LOG="$WORK/log" STATE="$WORK/state" GITHUB_REPOSITORY=o/r GH_TOKEN=t NAME=demo \
    GITHUB_STEP_SUMMARY="$WORK/summary" FAIL_DISPATCH="" NO_RUN="" OTHER_RUN="" OTHER_VERDICT=success FAIL_RUN="" REJECT_RUN="" HANG_RUN="" DEPLOYS="$deploys" "$@" \
    bash "$WORK/step.sh" 2>&1)"
  code=$?
  calls="$(cat "$WORK/log")"
}
check() { # check <name> <condition as a command>
  ran=$((ran + 1))
  if eval "$2"; then echo "ok   $1"; else failed=$((failed + 1)); echo "FAIL $1"; printf '%s\n%s\n' "$out" "$calls" | sed 's/^/     /'; fi
}
dispatched() { printf '%s\n' "$calls" | grep -c "^POST workflows/$1/dispatches"; }

TWO="deploy-a.yml:tap deploy-b.yml:no-tap"
run "$TWO"
check "both deploys green: exit 0" '[ "$code" = 0 ]'
check "both deploys are dispatched once each" '[ "$(dispatched deploy-a.yml)" = 1 ] && [ "$(dispatched deploy-b.yml)" = 1 ]'
check "the second is dispatched only after the first run read as completed" \
  '[ "$(printf "%s\n" "$calls" | grep -n "^GET runs/" | head -1 | cut -d: -f1)" -lt "$(printf "%s\n" "$calls" | grep -n "^POST workflows/deploy-b.yml" | cut -d: -f1)" ]'
check "the tapped deploy says it waits on a tap" 'printf "%s" "$out" | grep -q "deploy-a.yml: IT WAITS ON A lab-write TAP"'
check "the result counts what ran" 'printf "%s" "$out" | grep -q "ran 2 of 2 deploys for demo"'

run "$TWO" FAIL_RUN="deploy-a.yml"
check "a failed first deploy fails the job" '[ "$code" = 1 ]'
check "a failed first deploy stops the second from starting" '[ "$(dispatched deploy-b.yml)" = 0 ]'
check "the error names what is still to run, in order" 'printf "%s" "$out" | grep -q "Still to run, in this order: deploy-a.yml:tap deploy-b.yml:no-tap"'

run "$TWO" REJECT_RUN="deploy-a.yml"
check "a rejected approval stops the second deploy" '[ "$code" = 1 ] && [ "$(dispatched deploy-b.yml)" = 0 ]'

run "$TWO" HANG_RUN="deploy-a.yml"
check "a deploy that never finishes stops the second deploy" '[ "$code" = 1 ] && [ "$(dispatched deploy-b.yml)" = 0 ]'

run "$TWO" FAIL_DISPATCH="deploy-a.yml"
check "a refused dispatch stops the second deploy" '[ "$code" = 1 ] && [ "$(dispatched deploy-b.yml)" = 0 ]'

run "$TWO" NO_RUN="deploy-a.yml"
check "a dispatch that returns no run id stops the second deploy" '[ "$code" = 1 ] && [ "$(dispatched deploy-b.yml)" = 0 ]'
check "the job never searches for a run by time" '! printf "%s\n" "$calls" | grep -q "runs?"'

# Another dispatch of the same workflow is in flight. The job follows only the run its own call returned.
run "$TWO" OTHER_RUN="deploy-a.yml" OTHER_VERDICT=success FAIL_RUN="deploy-a.yml"
check "another run's success does not stand in for this run's failure" '[ "$code" = 1 ] && [ "$(dispatched deploy-b.yml)" = 0 ]'
run "$TWO" OTHER_RUN="deploy-a.yml" OTHER_VERDICT=failure
check "another run's failure does not stop this rotation" '[ "$code" = 0 ] && [ "$(dispatched deploy-b.yml)" = 1 ]'
check "the dispatch asks for the run it started" 'grep -q "return_run_details" "$WORK/step.sh"'

run "$TWO" FAIL_RUN="deploy-b.yml"
check "a failed last deploy fails the job and names it" '[ "$code" = 1 ] && printf "%s" "$out" | grep -q "in this order: deploy-b.yml:no-tap"'

for bad in "" "deploy-a.yml" "deploy-a.yml:maybe" "keys.yml:tap" "deploy-a.yml:tap;id" 'deploy-a.yml:tap $(id)'; do
  run "$bad"
  check "a deploy list of '$bad' is refused before any call" '[ "$code" = 1 ] && [ -z "$calls" ]'
done

# One rotation at a time, from plan to last deploy: the lock is on the workflow, not on one job.
python3 - "$ROOT/.github/workflows/rotate-secret.yml" <<'PY'
import sys, yaml
w = yaml.safe_load(open(sys.argv[1]))
ok = w.get("concurrency") == {"group": "rotate-secret", "cancel-in-progress": False} and not any("concurrency" in j for j in w["jobs"].values())
sys.exit(0 if ok else 1)
PY
lock=$?
out="" calls=""
check "the workflow holds one lock for the whole run, so a second rotation waits for the first one's deploys" '[ "$lock" = 0 ]'

echo "rotate-secret deploy tests: ran $ran checks, $failed failed"
[ "$failed" = 0 ] && [ "$ran" -ge 24 ]
