#!/usr/bin/env python3
"""Offline tests for scripts/staging-power.py: the per-site clocks, the box decision and the readers."""
import datetime as dt
import importlib.util
import pathlib
import sys

spec = importlib.util.spec_from_file_location("sp", pathlib.Path(__file__).with_name("staging-power.py"))
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)

NOW = dt.datetime(2026, 11, 14, 12, 0, tzinfo=dt.timezone.utc)
FRESH = NOW - dt.timedelta(minutes=20)
STALE = NOW - dt.timedelta(hours=3, minutes=1)
checked = 0


def eq(got, want, label):
    global checked
    checked += 1
    if got != want:
        print(f"FAIL {label}: got {got!r}, want {want!r}")
        sys.exit(1)


# site_action: each site decides on its own clock. A marker is the epoch second the clock started.
H = 3600
def ts(hours_ago):
    return int((NOW - dt.timedelta(hours=hours_ago)).timestamp())

def act(pending, push, marker, served):
    return sp.site_action(pending, push, marker, served, NOW)[0]

eq(act(True, FRESH, 0, False), "on", "pending, a recent push, no clock yet: on")
eq(act(True, FRESH, ts(5), True), "on", "a push newer than the clock restarts it")
eq(act(True, NOW - dt.timedelta(hours=6), ts(2), True), "none", "push older than the marker, 2h in: runs")
eq(act(True, NOW - dt.timedelta(hours=30), 0, False), "none", "a push over 24h old never starts a clock")
eq(act(True, NOW - dt.timedelta(hours=30), 0, True), "off", "a build served with no clock goes idle")
eq(act(True, NOW - dt.timedelta(hours=26), ts(25), True), "off", "clock over 24h, build served: off")
eq(act(True, NOW - dt.timedelta(hours=26), ts(25), False), "none", "clock over 24h, already idle: stays idle")
eq(act(True, NOW - dt.timedelta(hours=26), ts(24), True), "off", "exactly 24h is the limit")
eq(act(True, NOW - dt.timedelta(hours=26), ts(23.9), True), "none", "just under 24h still runs")
eq(act(True, None, ts(2), True), "none", "no push time, clock running")
eq(act(False, FRESH, ts(2), True), "reset", "merged: back to the placeholder")
eq(act(False, None, 0, False), "none", "nothing pending, nothing to reset")
eq(act(False, None, ts(30), False), "reset", "merged with a leftover marker: clear it")

# box_action: the box follows its sites.
eq(sp.box_action(False, ["on", "none"], [True, False], [True, False])[0], "start", "stopped, a site has a new push")
eq(sp.box_action(False, ["none", "none"], [False, False], [True, True])[0], "none", "stopped, no new push")
eq(sp.box_action(True, ["none", "off"], [True, False], [True, True])[0], "none", "one site served keeps the box up")
eq(sp.box_action(True, ["off", "off"], [False, False], [True, True])[0], "stop", "every pending site expired: stop")
eq(sp.box_action(True, ["reset", "off"], [False, False], [False, True])[0], "stop", "one merged, one expired: stop")
eq(sp.box_action(True, ["reset", "reset"], [False, False], [False, False])[0], "teardown", "nothing pending: teardown")
eq(sp.box_action(True, ["none", "reset"], [True, False], [True, False])[0], "none", "one merged, one running: keeps up")

# The clocks are separate: a push to one site starts that site alone.
eq([act(True, FRESH, 0, False), act(True, NOW - dt.timedelta(hours=6), ts(1), True)], ["on", "none"], "a push to one site leaves the other's clock alone")

# load_sites checks the shipped list
sites = sp.load_sites()
eq([x["name"] for x in sites], ["portfolio", "dashboard"], "the shipped site list")
for bad in ('[]', '[{"name": "A b", "base": "/x", "source": "branch", "repo": "o/r", "branch": "b"}]',
            '[{"name": "x", "base": "/x", "source": "branch", "repo": "o/r"}]'):
    tmp = pathlib.Path("/tmp/sites-test.json"); tmp.write_text(bad)
    old = sp.SITES_FILE; sp.SITES_FILE = tmp
    try:
        sp.load_sites(); eq(True, False, "bad list accepted: " + bad)
    except sp.Abort:
        eq(True, True, "bad list refused")
    finally:
        sp.SITES_FILE = old

# pending_from_files
eq(sp.pending_from_files([]), False, "identical branches")
eq(sp.pending_from_files([{"filename": ".github/workflows/sync-staging.yml"}]), False, "only .github differs")
eq(sp.pending_from_files([{"filename": ".github/x"}, {"filename": "src/pages.ts"}]), True, "a source file differs")
eq(sp.pending_from_files([{"filename": ".github/x"}] * sp.PAGE), True, "a full page of .github hides more: pending")

# newest_ui_commit skips the sync bot by author and by subject
def commit(sha, login, msg):
    return {"sha": sha, "author": {"login": login}, "commit": {"message": msg}}

log = [
    commit("a" * 40, "github-actions[bot]", "Merge main into staging"),
    commit("b" * 40, "petedillo", "Merge main into staging by hand"),
    commit("c" * 40, "petedillo", "Tighten the hero spacing"),
    commit("d" * 40, "petedillo", "older"),
]
eq(sp.newest_ui_commit(log)["sha"], "c" * 40, "skips bot and sync-subject commits")
eq(sp.newest_ui_commit(log[:1]), None, "only sync commits: none")
# A commit already on main is not a UI push, even when the sync put it in staging's history.
eq(sp.newest_ui_commit(log, frozenset({"c" * 40}))["sha"], "d" * 40, "skips a commit that is on main")
eq(sp.newest_ui_commit(log, frozenset({"c" * 40, "d" * 40})), None, "every commit is on main: no UI push")
eq(sp.newest_ui_commit([]), None, "empty log")
eq(sp.newest_ui_commit([{"sha": "e" * 40, "author": None, "commit": {"message": "UI fix"}}])["sha"], "e" * 40, "author may be null")

# newest_asset_time
eq(sp.newest_asset_time({"assets": []}), None, "release with no asset")
eq(sp.newest_asset_time({"assets": [{"updated_at": "2026-11-14T10:00:00Z"}, {"updated_at": "2026-11-14T11:00:00Z"}]}),
   dt.datetime(2026, 11, 14, 11, 0, tzinfo=dt.timezone.utc), "newest asset time")

# Forced modes through main(): a repeat start reaches the node on a running box, and a stop does not.
import contextlib, io
words = []
state = {"v": "staging-249: running"}
sp.shutil.which = lambda tool: "/usr/bin/" + tool
sp.node = lambda word, workdir: (words.append(word), state["v"])[1]
def forced(mode):
    words.clear()
    with contextlib.redirect_stdout(io.StringIO()):
        rc = sp.main(["staging-power.py", mode])
    return rc, list(words)
eq(forced("start"), (0, ["status", "start-manual"]), "a forced start on a running box still runs start-manual")
state["v"] = "staging-249: stopped"
eq(forced("start"), (0, ["status", "start-manual"]), "a forced start on a stopped box runs start-manual")
eq(forced("stop"), (0, ["status"]), "a forced stop on a stopped box does nothing")
state["v"] = "staging-249: running"
eq(forced("stop"), (0, ["status", "stop"]), "a forced stop on a running box runs stop")

print(f"staging-power: {checked} checks passed")
