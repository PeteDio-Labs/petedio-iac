#!/usr/bin/env python3
"""Tests for the Lab Villains node scripts (PET-954): villain-strike.sh and villain-undo.sh.

Offline. Each test copies the scripts into a temporary directory, points their lock, log and undo
paths there, and puts fake `pct`, `systemctl` and `systemd-run` first on PATH. The fakes keep each
decoy's state in files. Run: python3 scripts/test-villain-node.py
"""
import os, shutil, subprocess, tempfile, threading, time, unittest
from pathlib import Path

FILES = Path(__file__).resolve().parent.parent / "ansible" / "roles" / "villain" / "files"

PCT = r'''#!/bin/sh
S="$SIM/state"; echo "pct $*" >> "$SIM/calls"
case "$1" in
  config) [ -e "$S/$2.notdecoy" ] && { echo "hostname: vault-$2"; echo "net0: name=eth0,bridge=vmbr0"; exit 0; }
          echo "hostname: decoy-$( [ "$2" -lt 214 ] && echo marvel || echo dc )-$2"
          echo "net0: name=eth0,bridge=vmbr66,ip=10.66.0.$2/24"
          [ -e "$S/$2.lan" ] && echo "net1: name=eth1,bridge=vmbr0"; exit 0;;
  status) [ -e "$S/$2.stopped" ] && echo "status: stopped" || echo "status: running";;
  stop) [ -n "${SLOW_STOP:-}" ] && sleep "$SLOW_STOP"; touch "$S/$2.stopped";;
  start) rm -f "$S/$2.stopped";;
  reboot) ;;
  exec) v=$2; shift 3; case "$*" in
    "sh -c rm -f /etc/apt/apt.conf.d/99villain"*) rm -f "$S/$v.brokenapt" "$S/$v.slowapt" "$S/$v.holdlock";;
    "sh -c if systemctl is-enabled --quiet ssh.socket"*"systemctl start ssh.socket"*"systemctl start ssh") rm -f "$S/$v.sockoff" "$S/$v.sshoff";;
    "sh -c printf"*Pre-Invoke*) touch "$S/$v.brokenapt";;
    "sh -c printf"*Proxy*) touch "$S/$v.slowapt";;
    "sh -c rm -f \"\$2\"; nohup perl"*) touch "$S/$v.holdlock";;
    "systemctl is-active --quiet ssh") [ ! -e "$S/$v.sshoff" ] && [ ! -e "$S/$v.stopped" ];;
    "systemctl stop ssh.socket ssh") touch "$S/$v.sshoff" "$S/$v.sockoff";;
    "systemctl stop ssh") touch "$S/$v.sshoff";;
    "systemctl start ssh") rm -f "$S/$v.sshoff";;
  esac;;
esac
'''
SYSTEMCTL = r'''#!/bin/sh
S="$SIM/state"; echo "systemctl $*" >> "$SIM/calls"
case "$1" in
  list-units) [ -e "$S/listfail" ] && exit 1
    for f in "$S"/timer.*; do [ -e "$f" ] && echo "villain-deadman-${f##*.}.timer loaded active waiting x"; done; exit 0;;
  stop) n=$(echo "$2" | sed -n 's/villain-deadman-\([0-9]*\).timer/\1/p'); [ -n "$n" ] && rm -f "$S/timer.$n"; exit 0;;
esac
exit 0
'''
SYSTEMD_RUN = r'''#!/bin/sh
echo "systemd-run $*" >> "$SIM/calls"
for a in "$@"; do case "$a" in --unit=*) touch "$SIM/state/timer.${a#--unit=villain-deadman-}";; esac; done
'''

UNIVERSE = "210,211,212,213"


class Node(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        (self.d / "state").mkdir(); (self.d / "bin").mkdir()
        for name, body in (("pct", PCT), ("systemctl", SYSTEMCTL), ("systemd-run", SYSTEMD_RUN)):
            p = self.d / "bin" / name; p.write_text(body); p.chmod(0o755)
        for name in ("villain-strike.sh", "villain-undo.sh"):
            text = (FILES / name).read_text()
            text = (text.replace("/run/lab-villains.lock", str(self.d / "lock"))
                        .replace("/var/log/villain.log", str(self.d / "log"))
                        .replace("/usr/local/sbin/villain-undo", str(self.d / "villain-undo.sh")))
            p = self.d / name; p.write_text(text); p.chmod(0o755)
        self.env = dict(os.environ, SIM=str(self.d), PATH=f"{self.d / 'bin'}:{os.environ['PATH']}")

    def tearDown(self):
        shutil.rmtree(self.d)

    def run_script(self, name, *args, env=None):
        return subprocess.run([str(self.d / name), *args], capture_output=True, text=True, env=env or self.env)

    def strike(self, *victims, check=False, env=None):
        args = (["--check"] if check else []) + ["thanos-1-x", "15", UNIVERSE, *victims]
        return self.run_script("villain-strike.sh", *args, env=env)

    def state(self):
        return sorted(p.name for p in (self.d / "state").iterdir())

    def test_strike_arms_then_stops_and_logs(self):
        p = self.strike("211:stop", "213:kill-service")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.state(), ["211.stopped", "213.sockoff", "213.sshoff", "timer.211", "timer.213"])
        calls = (self.d / "calls").read_text().splitlines()
        arm = max(i for i, c in enumerate(calls) if c.startswith("systemd-run"))
        fault = min(i for i, c in enumerate(calls) if c in ("pct stop 211", "pct exec 213 -- systemctl stop ssh.socket ssh"))
        self.assertLess(arm, fault, "every dead-man arms before the first fault")
        self.assertIn("arming", p.stdout)
        self.assertEqual(len((self.d / "log").read_text().splitlines()), 2)

    def test_each_new_fault_lands_and_the_undo_clears_it(self):
        for fault, marker in (("broken-apt", "brokenapt"), ("slow-apt", "slowapt"), ("hold-lock", "holdlock"),
                              ("kill-service", "sockoff")):
            p = self.strike(f"211:{fault}")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn(f"211.{marker}", self.state(), fault)
            self.assertNotIn("pct stop 211", (self.d / "calls").read_text())
            u = self.run_script("villain-undo.sh", "211")
            self.assertEqual(u.returncode, 0, u.stderr)
            self.assertEqual(self.state(), [], f"{fault}: the undo cleared the fault and its timer")
            (self.d / "calls").unlink()

    def test_leave_down_stops_the_decoy_and_the_undo_starts_it(self):
        self.assertEqual(self.strike("212:leave-down").returncode, 0)
        self.assertIn("212.stopped", self.state())
        self.assertEqual(self.run_script("villain-undo.sh", "212").returncode, 0)
        self.assertEqual(self.state(), [])

    def test_duo_strikes_two_decoys_under_one_run(self):
        p = self.strike("211:broken-apt", "213:hold-lock")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.state(), ["211.brokenapt", "213.holdlock", "timer.211", "timer.213"])
        self.assertEqual(len((self.d / "log").read_text().splitlines()), 2)

    def test_check_changes_nothing(self):
        p = self.strike("211:stop", check=True)
        self.assertEqual(p.returncode, 0, p.stderr); self.assertIn("nothing changed", p.stdout)
        self.assertEqual(self.state(), [])

    def test_refuses_when_the_timer_read_fails(self):
        (self.d / "state" / "listfail").touch()
        for check in (True, False):
            p = self.strike("211:stop", check=check)
            self.assertEqual(p.returncode, 2); self.assertIn("could not read the dead-man timers", p.stderr)
        self.assertNotIn("pct stop", (self.d / "calls").read_text())

    def test_refuses_with_a_timer_armed_even_when_every_decoy_is_up(self):
        (self.d / "state" / "timer.212").touch()
        p = self.strike("211:stop")
        self.assertEqual(p.returncode, 2); self.assertIn("dead-man timer is armed", p.stderr)
        self.assertNotIn("arming", p.stdout)

    def test_refuses_when_a_universe_decoy_is_down(self):
        (self.d / "state" / "212.sshoff").touch()
        p = self.strike("211:stop")
        self.assertEqual(p.returncode, 2); self.assertIn("212 has sshd inactive", p.stderr)

    def test_refuses_a_non_decoy_and_a_nic_off_vmbr66(self):
        (self.d / "state" / "210.notdecoy").touch()
        self.assertIn("210 is not a decoy", self.strike("211:stop").stderr)
        (self.d / "state" / "210.notdecoy").unlink(); (self.d / "state" / "212.lan").touch()
        self.assertIn("212 has a NIC off vmbr66", self.strike("211:stop").stderr)
        self.assertNotIn("pct stop", (self.d / "calls").read_text())

    def test_refuses_a_victim_outside_the_universe_and_a_bad_fault(self):
        self.assertIn("not in the universe", self.strike("215:stop").stderr)
        self.assertIn("fault rm is unknown", self.strike("211:rm").stderr)

    def test_second_strike_refuses_after_the_first(self):
        self.assertEqual(self.strike("211:stop").returncode, 0)
        p = self.strike("212:stop", "213:stop")
        self.assertEqual(p.returncode, 2); self.assertNotIn("212.stopped", self.state())

    def test_undo_waits_for_a_strike_in_flight(self):
        env = dict(self.env, SLOW_STOP="2")
        t = threading.Thread(target=self.strike, args=("211:stop",), kwargs={"env": env}); t.start()
        for _ in range(100):
            if "systemd-run" in (self.d / "calls").read_text() if (self.d / "calls").exists() else False:
                break
            time.sleep(0.05)
        u = self.run_script("villain-undo.sh", "211")
        t.join()
        self.assertEqual(u.returncode, 0, u.stderr)
        self.assertEqual(self.state(), [], "the undo ran after the strike, so the decoy is up and its timer gone")

    def test_undo_refuses_a_non_decoy(self):
        (self.d / "state" / "210.notdecoy").touch()
        p = self.run_script("villain-undo.sh", "210")
        self.assertEqual(p.returncode, 2); self.assertNotIn("pct start", (self.d / "calls").read_text())

class RealHold(unittest.TestCase):
    """The lock holder and its cleanup run for real here, not through the fake pct."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.strike = (FILES / "villain-strike.sh").read_text()
        line = next(l for l in self.strike.splitlines() if l.strip().startswith("'use Fcntl"))
        self.perl = line.strip().rstrip("\\").strip()[1:-1]

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_the_holder_blocks_an_fcntl_lock_and_the_cleanup_frees_it(self):
        import fcntl
        lock, pidf = self.d / "lock", self.d / "hold.pid"
        proc = subprocess.Popen(["perl", "-e", self.perl, str(lock), str(pidf)])
        threading.Thread(target=proc.wait, daemon=True).start()  # init reaps the holder in a decoy
        for _ in range(100):
            if pidf.exists() and pidf.read_text().strip():
                break
            time.sleep(0.05)
        pid = int(pidf.read_text())
        f = open(lock, "a")
        with self.assertRaises(OSError):  # apt's own kind of lock cannot be taken
            fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        undo = (FILES / "villain-undo.sh").read_text()
        clean = next(l for l in undo.splitlines() if l.startswith("clean='"))[len("clean='"):-1]
        clean = clean.replace("/run/villain-hold.pid", str(pidf)).replace("/etc/apt/apt.conf.d/99villain", str(self.d / "x"))
        r = subprocess.run(["sh", "-c", clean], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(pidf.exists())
        fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)  # free now
        self.assertFalse(os.path.exists(f"/proc/{pid}"))

    def test_the_strike_does_not_use_flock_for_the_package_lock(self):
        self.assertNotIn("flock /var/lib/dpkg", self.strike)
        self.assertIn("F_SETLK", self.strike)


if __name__ == "__main__":
    unittest.main()
