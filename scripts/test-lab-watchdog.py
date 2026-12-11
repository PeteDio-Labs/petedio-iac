#!/usr/bin/env python3
"""Test roles/lab-watchdog's probe (PET-707) without a Discord, a Kuma or a pete-bot.

The probe is a templated shell script, and each of its failure modes would pass a deploy
and still page nobody:

- a post that fails must exit non-zero, or the unit reads green over an alert never sent;
- one failed post must not stop another target's marker from being written, or the next
  cycle repeats a DOWN;
- the bot token must not reach curl's argv, where `ps` shows it.

It renders the real template, points it at a fake Discord that fails for chosen messages,
and runs it under a temp state directory. A curl shim on PATH records every argv.

Run:  python3 scripts/test-lab-watchdog.py     (needs python3-jinja2 and PyYAML)
"""
import os
import shlex
import subprocess
import sys
import tempfile

import jinja2
import yaml

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
ROLE = os.path.join(ROOT, "ansible", "roles", "lab-watchdog")
SECRET = 'header = "Authorization: Bot SECRET-TOKEN"'

failures = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + detail))
    if not ok:
        failures.append(name)


def render(targets, quiet=""):
    defaults = yaml.safe_load(open(os.path.join(ROLE, "defaults", "main.yml")))
    defaults["lab_watchdog_targets"] = targets
    defaults["lab_watchdog_quiet_start"] = quiet
    env = jinja2.Environment()
    env.filters["quote"] = shlex.quote
    return env.from_string(open(os.path.join(ROLE, "templates", "lab-watchdog.sh.j2")).read()).render(**defaults)


# The curl shim answers probes from a table in $LW_ANSWERS (url=code), and answers the
# Discord with failure when the body holds $LW_FAIL_MSG. It logs every argv to $LW_ARGV.
SHIM = r'''#!/usr/bin/env bash
printf '%s\n' "$*" >> "$LW_ARGV"
# curl reads a -K config file; log its content apart from argv, as a real curl would use it.
prev=""; for a in "$@"; do [ "$prev" = "-K" ] && [ -r "$a" ] && { echo "K-FILE $a" >> "$LW_CFG"; cat "$a" >> "$LW_CFG"; }; prev="$a"; done
url="${@: -1}"
case "$*" in *heartbeat*) [ -n "${LW_FAIL_BEAT:-}" ] && { echo "curl: (28) Resolving timed out after 10001 milliseconds" >&2; exit 28; }; exit 0 ;; esac
body=""; while [ $# -gt 0 ]; do case "$1" in -d) body="$2"; shift ;; esac; shift; done
if [ -n "$body" ]; then
  cat > /dev/null
  [ -n "${LW_FAIL_MSG:-}" ] && case "$body" in *"$LW_FAIL_MSG"*) exit 22 ;; esac
  exit 0
fi
grep -F "$url=" "$LW_ANSWERS" | head -1 | cut -d= -f2- | tr -d '\n'
'''


class Rig:
    def __init__(self, targets, quiet=""):
        self.tmp = tempfile.mkdtemp()
        t = self.tmp
        os.makedirs(os.path.join(t, "bin"))
        os.makedirs(os.path.join(t, "state"))
        shim = os.path.join(t, "bin", "curl")
        open(shim, "w").write(SHIM)
        os.chmod(shim, 0o755)
        script = render(targets, quiet)
        script = script.replace("STATE=/var/lib/lab-watchdog", "STATE=%s/state" % t)
        script = script.replace("DISCORD_CURL=/etc/lab-watchdog/discord.curl", "DISCORD_CURL=%s/hook" % t)
        script = script.replace("HUB_CURL=/etc/lab-watchdog/hub.curl", "HUB_CURL=%s/hub" % t)
        script = script.replace("BEAT_FILE=/etc/lab-watchdog/heartbeat", "BEAT_FILE=%s/heartbeat" % t)
        self.path = os.path.join(t, "lw.sh")
        open(self.path, "w").write(script)
        open(os.path.join(t, "hook"), "w").write(SECRET + "\n")
        self.answers = {}

    def run(self, answers, fail_msg="", *args, fail_beat=False):
        t = self.tmp
        with open(os.path.join(t, "answers"), "w") as f:
            for url, code in answers.items():
                f.write("%s=%s\n" % (url, code))
        env = dict(os.environ, PATH=os.path.join(t, "bin") + ":" + os.environ["PATH"],
                   LW_ANSWERS=os.path.join(t, "answers"), LW_ARGV=os.path.join(t, "argv"), LW_CFG=os.path.join(t, "cfg"),
                   LAB_WATCHDOG_NOW=getattr(self, 'now', ''), LW_FAIL_MSG=fail_msg, LW_FAIL_BEAT="1" if fail_beat else "")
        r = subprocess.run(["bash", self.path, *args], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return r

    def posts(self):
        p = os.path.join(self.tmp, "argv")
        lines = open(p).read().splitlines() if os.path.exists(p) else []
        return [ln for ln in lines if "-d " in ln]

    def cfg_text(self):
        p = os.path.join(self.tmp, "cfg")
        return open(p).read() if os.path.exists(p) else ""

    def argv_text(self):
        p = os.path.join(self.tmp, "argv")
        return open(p).read() if os.path.exists(p) else ""

    def marker(self, name):
        return os.path.exists(os.path.join(self.tmp, "state", name + ".posted"))


A, B = "http://a.test/", "http://b.test/"
TARGETS = [{"name": "alpha", "url": A, "ok": "200"}, {"name": "bravo", "url": B, "ok": "200"}]
DOWN = {A: "000", B: "000"}
UP = {A: "200", B: "200"}

# 1. Threshold: one failed run posts nothing; the second posts once per target.
r = Rig(TARGETS)
r.run(DOWN)
check("one failed run posts nothing", len(r.posts()) == 0)
res = r.run(DOWN)
check("second failed run posts once per target", len(r.posts()) == 2 and res.returncode == 0, res.stderr)
r.run(DOWN)
check("a third failed run does not repeat", len(r.posts()) == 2)

# 2. Recovery posts nothing (Pedro, 2026-12-11) and clears the marker.
res = r.run(UP)
check("recovery posts nothing and clears the marker", len(r.posts()) == 2 and not r.marker("alpha"))
r.run(UP)
check("a healthy run posts nothing", len(r.posts()) == 2)

# 3. A failed post exits non-zero, writes no marker, and the next run retries it.
r = Rig(TARGETS)
r.run(DOWN)
res = r.run(DOWN, fail_msg="DOWN: alpha")
check("a failed post exits non-zero", res.returncode != 0)
check("a failed post leaves its own marker unwritten", not r.marker("alpha"))
check("a successful post in the same run still writes its marker", r.marker("bravo"),
      "bravo's marker depends on alpha's failure (PET-707 review)")
res = r.run(DOWN)
check("the next run retries only the failed post", len(r.posts()) == 3 and res.returncode == 0)

# 4. The bot token never reaches argv, in a post or in --test.
res = r.run(UP, "", "--test")
check("--test posts", res.returncode == 0 and "posted" in res.stdout, res.stderr)
check("the bot token is absent from curl's argv", "SECRET-TOKEN" not in r.argv_text())
check("the post reads the Discord config through -K", "-K " in r.argv_text() and "SECRET-TOKEN" in r.cfg_text(), r.argv_text())

# 5. --check posts nothing and changes no state.
r = Rig(TARGETS)
r.run(DOWN, "", "--check")
r.run(DOWN, "", "--check")
check("--check posts nothing and writes no marker", len(r.posts()) == 0 and not r.marker("alpha"))

# 6. No daily DM: an all-up run posts nothing, and prints what it examined.
r = Rig(TARGETS)
res = r.run(UP)
r.run(UP)
check("an all-up run posts nothing", len(r.posts()) == 0)
check("an all-up run prints how many targets it examined", "examined" in res.stdout and "answering" in res.stdout, res.stdout)

# 6b. A DOWN post waits inside the quiet window and goes out after it.
r = Rig(TARGETS, quiet="0230")
r.now = "0245"
for _ in range(4):
    r.run(DOWN)
check("a DOWN post is held in the quiet window", len(r.posts()) == 0)
r.now = "0335"
r.run(DOWN)
check("the held DOWN post goes out after the window", len(r.posts()) >= 1, str(r.posts()))

# 7. The off-site heartbeat (PET-722): sent each run when configured, never by --check, and a
# failed beat exits non-zero without blocking alerts.
r = Rig(TARGETS)
open(os.path.join(r.tmp, "heartbeat"), "w").write('url = "https://beat.test/"\n')
r.run(UP)
check("a run sends the heartbeat", "heartbeat" in r.argv_text())
r = Rig(TARGETS)
open(os.path.join(r.tmp, "heartbeat"), "w").write('url = "https://beat.test/"\n')
r.run(UP, "", "--check")
check("--check sends no heartbeat", "heartbeat" not in r.argv_text())
r = Rig(TARGETS)
open(os.path.join(r.tmp, "heartbeat"), "w").write('url = "https://beat.test/"\n')
r.run(DOWN)
res = r.run(DOWN, "", fail_beat=True)
check("a failed heartbeat exits non-zero", res.returncode != 0)
check("a failed heartbeat still posts the DOWN alerts", len(r.posts()) == 2)
check("no heartbeat file means no beat and a clean exit",
      Rig(TARGETS).run(UP).returncode == 0)

# 8. The outage note (PET-907): failed beats record the first error, and the first good beat carries it.
r = Rig(TARGETS)
open(os.path.join(r.tmp, "heartbeat"), "w").write('url = "https://beat.test/"\n')
r.run(UP, "", fail_beat=True)
r.run(UP, "", fail_beat=True)
rec = open(os.path.join(r.tmp, "state", "beat.fail")).read().split()
check("failed beats record first time, count and error", len(rec) == 3 and rec[1] == "2" and "Resolving" in rec[2], str(rec))
r.run(UP)
check("the first good beat carries the note", "X-Outage-Note: first=" in r.argv_text() and "missed=2" in r.argv_text())
check("the note is cleared after a good beat", not os.path.exists(os.path.join(r.tmp, "state", "beat.fail")))
open(os.path.join(r.tmp, "argv"), "w").close()
r.run(UP)
check("a later beat carries no note", "X-Outage-Note" not in r.argv_text())

# 9. With a hub config every post goes to the hub as a page with the target as its key, and the Discord config is not used.
r = Rig(TARGETS)
open(os.path.join(r.tmp, "hub"), "w").write('url = "http://hub.test/v1/post"\nheader = "Authorization: Bearer HUB-TOKEN"\n')
r.run(DOWN)
res = r.run(DOWN)
posts = r.posts()
check("hub: one page per target", len(posts) == 2 and res.returncode == 0, str(posts))
check("hub: the post names the hub config", all(os.path.join(r.tmp, "hub") in p for p in posts), str(posts))
check("hub: the body is a page keyed by the target", all('"severity":"page"' in p and '"key":"' in p for p in posts), str(posts))
check("hub: the Discord config is not read", os.path.join(r.tmp, "hook") not in "\n".join(posts))
check("hub: the bearer does not reach argv", "HUB-TOKEN" not in r.argv_text())

print("\n%d failure(s)" % len(failures))
sys.exit(1 if failures else 0)
