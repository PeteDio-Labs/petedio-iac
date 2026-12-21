#!/bin/sh
# Tests the node command's stop-time record with a fake pct, systemctl and state directory.
# Run: sh scripts/test-staging-power-node.sh
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/bin"
# Rewrite the record path into the temp dir; everything else runs as shipped.
sed -e "s#/var/lib/staging-power#$tmp/state#g" -e "s#^LOCK_WAIT_S=60#LOCK_WAIT_S=1#" -e "s#^WAKE_WAIT_S=60#WAKE_WAIT_S=0#" "$here/ansible/playbooks/files/staging-power-node.sh" > "$tmp/node.sh"
cat > "$tmp/bin/pct" <<'F'
#!/bin/sh
case "$1" in
  config) echo "hostname: staging-249" ;;
  status) echo "status: $(cat "$FAKE/pctstate")" ;;
  shutdown) echo stopped > "$FAKE/pctstate" ;;
  start) echo running > "$FAKE/pctstate" ;;
  exec) shift 4; "$FAKE/staging-site" "$@" ;;
esac
F
# A fake in-container staging-site, backed by link files in $FAKE/links.
cat > "$tmp/staging-site" <<'F'
#!/bin/sh
case "$1" in
  list) [ ! -e "$FAKE/listfail" ] || exit 1; [ ! -e "$FAKE/listempty" ] || exit 0; printf 'portfolio\ndashboard\n' ;;
  shown) cat "$FAKE/links/$2" 2>/dev/null || echo idle ;;
  off) mkdir -p "$FAKE/links"; echo idle > "$FAKE/links/$2" ;;
  on) mkdir -p "$FAKE/links"; echo "$2" >> "$FAKE/onlog" ;;
esac
F
chmod +x "$tmp/staging-site"
cat > "$tmp/bin/systemctl" <<'F'
#!/bin/sh
cat "$FAKE/ts" 2>/dev/null || true
F
chmod +x "$tmp/bin/pct" "$tmp/bin/systemctl"
export FAKE="$tmp" PATH="$tmp/bin:$PATH"
run() { SSH_ORIGINAL_COMMAND=$1 bash "$tmp/node.sh"; }
fail=0
check() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: got '$2', want '$3'"; fail=1; fi; }

echo running > "$tmp/pctstate"; echo "Thu 2026-11-19 01:00:00 UTC" > "$tmp/ts"
out=$(run clock); case "$out" in "staging-249: running "[1-9]*) r=ok ;; *) r="$out" ;; esac
check "running clock has a start time" "$r" ok

run stop >/dev/null
check "stop writes the record" "$([ -s "$tmp/state/stopped-249" ] && echo yes)" yes
: > "$tmp/ts"   # systemd forgot the unit
recorded=$(cat "$tmp/state/stopped-249")
out=$(run clock)
check "stopped clock reads the record when systemd has none" "$out" "staging-249: stopped $recorded"

rm -f "$tmp/state/stopped-249"
out=$(run clock); got=${out##* }
check "stopped with no record at all still reports a time" "$([ "$got" -gt 0 ] && echo yes)" yes

run start >/dev/null
check "start removes the record" "$([ -e "$tmp/state/stopped-249" ] && echo kept || echo gone)" gone
rm -f "$tmp/state"/site-*  # the reap tests below start with no clock at all
# Site words. The clock marker is a host file, so a stopped box still has it.
echo running > "$tmp/pctstate"; mkdir -p "$tmp/links"; echo served > "$tmp/links/portfolio"
out=$(run sites)
check "sites lists both with no marker" "$out" "staging-249: sites dashboard=0:idle portfolio=0:served"
run "site-on portfolio" >/dev/null
out=$(run sites); case "$out" in *"portfolio="[1-9]*":served"*) r=ok ;; *) r="$out" ;; esac
check "site-on writes a marker" "$r" ok
run "site-off portfolio" >/dev/null
out=$(run sites); case "$out" in *"portfolio="[1-9]*":idle"*) r=ok ;; *) r="$out" ;; esac
check "site-off idles the site and keeps the marker" "$r" ok
echo stopped > "$tmp/pctstate"
out=$(run sites); case "$out" in *"portfolio="[1-9]*":idle"*) r=ok ;; *) r="$out" ;; esac
check "a stopped box still reports the marker" "$r" ok
run "site-reset portfolio" >/dev/null
check "site-reset removes the marker" "$([ -e "$tmp/state/site-portfolio" ] && echo kept || echo gone)" gone
if run "site-off portfolio" >/dev/null 2>&1; then r=allowed; else r=refused; fi
check "site-off on a stopped box is refused" "$r" refused
echo running > "$tmp/pctstate"
if run "site-on ../etc" >/dev/null 2>&1; then r=allowed; else r=refused; fi
check "a path in the site name is refused" "$r" refused
if run "site-on a b" >/dev/null 2>&1; then r=allowed; else r=refused; fi
check "a name with a space is refused" "$r" refused

# reap: stop a running box only when no site clock has time left.
mkdir -p "$tmp/state"; rm -f "$tmp/state"/site-*
ago() { date -u -d "@$(( $(date +%s) - $1 ))" +"%a %F %T UTC"; }
marker() { echo $(( $(date +%s) - $2 )) > "$tmp/state/site-$1"; }
echo running > "$tmp/pctstate"; ago 7200 > "$tmp/ts"
out=$(run reap)
check "reap stops a box with no markers" "$(cat "$tmp/pctstate")" stopped
case "$out" in *"reap stopped the box: 0 site clock(s) examined"*) r=ok ;; *) r="$out" ;; esac
check "reap says how many clocks it examined" "$r" ok
check "reap records the stop time" "$([ -s "$tmp/state/stopped-249" ] && echo yes)" yes

echo running > "$tmp/pctstate"; marker portfolio 90000; marker dashboard 100000
out=$(run reap)
check "reap stops a box whose clocks all ran out" "$(cat "$tmp/pctstate")" stopped

echo running > "$tmp/pctstate"; marker portfolio 90000; marker dashboard 3600
out=$(run reap)
check "reap keeps a box while one clock has time left" "$(cat "$tmp/pctstate")" running
case "$out" in *"1 of 2 site clock(s) have time left"*) r=ok ;; *) r="$out" ;; esac
check "reap names the clocks that have time" "$r" ok

echo running > "$tmp/pctstate"; rm -f "$tmp/state"/site-*; ago 120 > "$tmp/ts"
out=$(run reap)
check "reap keeps a box inside the start grace" "$(cat "$tmp/pctstate")" running

: > "$tmp/ts"
if run reap >/dev/null 2>&1; then r=ok; else r=$?; fi
check "reap exits 5 and keeps a box with no readable start time" "$r $(cat "$tmp/pctstate")" "5 running"

ago 7200 > "$tmp/ts"; echo "not-a-number" > "$tmp/state/site-portfolio"
out=$(run reap)
check "reap counts an unreadable marker as no time" "$(cat "$tmp/pctstate")" stopped

echo stopped > "$tmp/pctstate"
out=$(run reap)
case "$out" in *"examined 0 site clock(s); the box is stopped"*) r=ok ;; *) r="$out" ;; esac
check "reap leaves a stopped box alone" "$r" ok

# The grace and start-time paths say they examined no clock.
echo running > "$tmp/pctstate"; rm -f "$tmp/state"/site-*; ago 120 > "$tmp/ts"
out=$(run reap)
case "$out" in *"reap examined 0 site clock(s) and kept the box: it started"*) r=ok ;; *) r="$out" ;; esac
check "the grace outcome says it examined 0 clocks" "$r" ok
: > "$tmp/ts"
out=$(run reap 2>&1 || true)
case "$out" in *"reap examined 0 site clock(s) and kept the box: its start time could not be read"*) r=ok ;; *) r="$out" ;; esac
check "the unreadable-start outcome says it examined 0 clocks" "$r" ok

# A renewal that lands on a stopped box starts it before it writes the marker.
echo stopped > "$tmp/pctstate"; rm -f "$tmp/state"/site-*
run "site-on portfolio" >/dev/null
check "site-on starts a stopped box" "$(cat "$tmp/pctstate")" running
check "site-on writes the marker" "$([ -s "$tmp/state/site-portfolio" ] && echo yes)" yes

# Two commands never overlap: a held lock makes the next command exit 6 without acting.
echo running > "$tmp/pctstate"; ago 7200 > "$tmp/ts"; rm -f "$tmp/state"/site-*
( flock 9; sleep 4 ) 9> "$tmp/state/lock" &
holder=$!; sleep 1
if run reap >/dev/null 2>&1; then r=ran; else r=$?; fi
check "a command that cannot get the lock exits 6" "$r" 6
check "and leaves the box as it was" "$(cat "$tmp/pctstate")" running
wait "$holder"
out=$(run reap)
check "the same command runs once the lock is free" "$(cat "$tmp/pctstate")" stopped


# reap puts every site back on its placeholder before it stops the box, and keeps the markers.
echo running > "$tmp/pctstate"; ago 7200 > "$tmp/ts"; rm -f "$tmp/state"/site-*
mkdir -p "$tmp/links"; echo served > "$tmp/links/portfolio"; echo served > "$tmp/links/dashboard"
marker portfolio 90000; marker dashboard 100000
run reap >/dev/null
check "reap stopped the box" "$(cat "$tmp/pctstate")" stopped
check "reap idled the portfolio first" "$(cat "$tmp/links/portfolio")" idle
check "reap idled the dashboard first" "$(cat "$tmp/links/dashboard")" idle
set -- "$tmp/state"/site-*
check "reap keeps both markers" "$#" 2
# A renewal of one site afterwards starts the box with the other site still on its placeholder.
run "site-on portfolio" >/dev/null; echo served > "$tmp/links/portfolio"
check "a renewal after a reap starts the box" "$(cat "$tmp/pctstate")" running
check "and the other site stays idle" "$(cat "$tmp/links/dashboard")" idle


# A failed site-list read leaves the box running and exits non-zero.
echo running > "$tmp/pctstate"; ago 7200 > "$tmp/ts"; rm -f "$tmp/state"/site-*; : > "$tmp/listfail"
if run reap >/dev/null 2>&1; then r=ok; else r=failed; fi
check "reap exits non-zero when the site list cannot be read" "$r" failed
check "and the box keeps running" "$(cat "$tmp/pctstate")" running
rm -f "$tmp/listfail"

# A forced start writes a clock marker for every site, so reap and the automatic mode both honor it.
echo stopped > "$tmp/pctstate"; rm -f "$tmp/state"/site-*
run start-manual >/dev/null
out=$(run sites); case "$out" in *"dashboard="[1-9]*"portfolio="[1-9]*) r=ok ;; *) r="$out" ;; esac
check "start-manual writes a clock for each site" "$r" ok
ago 3600 > "$tmp/ts"
out=$(run reap)
check "reap keeps a manually started box" "$(cat "$tmp/pctstate")" running
case "$out" in *"2 of 2 site clock(s) have time left"*) r=ok ;; *) r="$out" ;; esac
check "and counts both clocks" "$r" ok
run stop >/dev/null
check "no box-wide clock file exists" "$([ -e "$tmp/state/manual-start" ] && echo kept || echo gone)" gone

# A site list that comes back empty stops a forced start before any clock is written.
echo stopped > "$tmp/pctstate"; rm -f "$tmp/state"/site-*; : > "$tmp/listempty"
if run start-manual >/dev/null 2>&1; then r=ok; else r=$?; fi
check "start-manual exits 8 on an empty site list" "$r" 8
set -- "$tmp/state"/site-*
check "and writes no clock" "$([ -e "$1" ] && echo kept || echo gone)" gone
rm -f "$tmp/listempty"

# site-on and start tell the box's sites they are on, so an idle site forgets its live build.
rm -f "$tmp/onlog"; echo running > "$tmp/pctstate"
run "site-on portfolio" >/dev/null
check "site-on tells the site it is on" "$(cat "$tmp/onlog")" portfolio
rm -f "$tmp/onlog"; echo stopped > "$tmp/pctstate"
run start-manual >/dev/null
check "start-manual tells every site it is on" "$(tr '\n' ' ' < "$tmp/onlog")" "portfolio dashboard "
# A cold automatic start with one fresh site and one expired site: start, then site-on for the fresh one.
rm -f "$tmp/onlog" "$tmp/state"/site-*; echo stopped > "$tmp/pctstate"
run start >/dev/null; run "site-on portfolio" >/dev/null
check "an automatic start wakes only the chosen site" "$(tr '\n' ' ' < "$tmp/onlog")" "portfolio "
set -- "$tmp/state"/site-*
check "and writes a clock for that site alone" "$#" 1
rm -f "$tmp/onlog"; : > "$tmp/listfail"
if run "site-on portfolio" >/dev/null 2>&1; then r=ok; else r=$?; fi
check "site-on exits 7 when the box never answers" "$r" 7
rm -f "$tmp/state/site-portfolio"
: > "$tmp/listfail"; run "site-on portfolio" >/dev/null 2>&1 || true
check "a failed wake leaves no new clock, so the next automatic run retries" "$([ -e "$tmp/state/site-portfolio" ] && echo kept || echo gone)" gone
rm -f "$tmp/listfail"

echo "examined 50 cells"
exit $fail
