#!/usr/bin/env python3
"""Tests for the Lab Villains node scripts (PET-954): villain-strike.sh and villain-undo.sh.

Offline. Each test copies the scripts into a temporary directory, points their lock, log and undo
paths there, and puts fake `pct`, `systemctl` and `systemd-run` first on PATH. The fakes keep each
decoy's state in files. Run: python3 scripts/test-villain-node.py
"""
import os, re, shutil, subprocess, tempfile, threading, time, unittest
from pathlib import Path

FILES = Path(__file__).resolve().parent.parent / "ansible" / "roles" / "villain" / "files"

PCT = r'''#!/bin/sh
S="$SIM/state"; echo "pct $*" >> "$SIM/calls"
case "$1" in
  config) [ -e "$S/$2.notdecoy" ] && { echo "hostname: vault-$2"; echo "net0: name=eth0,bridge=vmbr0"; exit 0; }
          echo "hostname: decoy-$( [ "$2" -lt 214 ] && echo marvel || echo dc )-$2"
          echo "net0: name=eth0,bridge=vmbr66,ip=10.66.0.$2/24"
          [ -e "$S/$2.lan" ] && echo "net1: name=eth1,bridge=vmbr0"
          [ -e "$S/$2.mp" ] && echo "mp0: /mnt/media,mp=/mnt/media"
          if [ -e "$S/$2.bigdisk" ]; then echo "rootfs: local:$2/vm-$2-disk-0.raw,size=8G"
          else echo "rootfs: local:$2/vm-$2-disk-0.raw,size=2G"; fi; exit 0;;
  status) [ -e "$S/$2.stopped" ] && echo "status: stopped" || echo "status: running";;
  stop) [ -n "${SLOW_STOP:-}" ] && sleep "$SLOW_STOP"; touch "$S/$2.stopped";;
  start) rm -f "$S/$2.stopped" "$S/$2.stuck";;
  reboot) ;;
  fstrim) [ -e "$S/fstrimfail" ] && exit 1; exit 0;;
  exec) v=$2; shift 3; case "$*" in
    "sh -c rm -f /etc/apt/apt.conf.d/99villain"*) [ -e "$S/$v.stuck" ] && [ -e "$S/$v.load" ] && exit 1
                                                 rm -f "$S/$v.brokenapt" "$S/$v.slowapt" "$S/$v.holdlock" "$S/$v.load" "$S/$v.fill";;
    "sh -c rm -f /run/villain-load.pid; setsid"*) touch "$S/$v.load"; echo "$*" > "$S/$v.loadcmd";;
    "sh -c a=\$(df"*) touch "$S/$v.fill";;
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

DF = r'''#!/bin/sh
echo "df $*" >> "$SIM/calls"
echo " Avail"
case "$*" in *-B1*) echo " ${FREE_B:-$(( ${FREE_G:-100} * 1073741824 ))}";; *) echo " ${FREE_G:-100}G";; esac
'''

UNIVERSE = "210,211,212,213"


class Node(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        (self.d / "state").mkdir(); (self.d / "bin").mkdir()
        for name, body in (("pct", PCT), ("systemctl", SYSTEMCTL), ("systemd-run", SYSTEMD_RUN), ("df", DF)):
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

    def test_round_two_faults_land_and_the_undo_clears_them(self):
        for fault, marker in (("cpu-burn", "load"), ("mem-squeeze", "load"), ("mem-exhaust", "load"),
                              ("disk-fill", "fill")):
            p = self.strike(f"211:{fault}")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn(f"211.{marker}", self.state(), fault)
            self.assertNotIn("pct stop 211", (self.d / "calls").read_text())
            u = self.run_script("villain-undo.sh", "211")
            self.assertEqual(u.returncode, 0, u.stderr)
            self.assertEqual([x for x in self.state() if not x.endswith("loadcmd")], [], fault)
            self.assertIn("pct fstrim 211", (self.d / "calls").read_text(), "the undo hands the space back")
            (self.d / "calls").unlink()

    def test_each_load_runs_as_a_named_group(self):
        for fault in ("cpu-burn", "mem-squeeze", "mem-exhaust"):
            self.assertEqual(self.strike(f"212:{fault}").returncode, 0)
            cmd = (self.d / "state" / "212.loadcmd").read_text()
            self.assertIn("setsid sh -c", cmd); self.assertIn("villain-load", cmd)
            self.run_script("villain-undo.sh", "212")

    def test_disk_fill_refuses_a_big_image_a_mount_point_or_a_full_node(self):
        (self.d / "state" / "211.bigdisk").touch()
        p = self.strike("211:disk-fill")
        self.assertEqual(p.returncode, 2); self.assertIn("over the 2G cap", p.stderr)
        (self.d / "state" / "211.bigdisk").unlink(); (self.d / "state" / "211.mp").touch()
        p = self.strike("211:disk-fill")
        self.assertEqual(p.returncode, 2); self.assertIn("mount point", p.stderr)
        (self.d / "state" / "211.mp").unlink()
        p = self.strike("211:disk-fill", env=dict(self.env, FREE_G="21"))
        self.assertEqual(p.returncode, 2); self.assertIn("needs 22G", p.stderr)
        self.assertEqual(self.state(), [], "a refused disk-fill arms nothing and fills nothing")
        p = self.strike("211:disk-fill", env=dict(self.env, FREE_G="22"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.run_script("villain-undo.sh", "211")
        # 21.9 GiB free: df -BG would say 22G and pass. In bytes it is short of 22 GiB, so it refuses.
        p = self.strike("211:disk-fill", env=dict(self.env, FREE_B=str(int(21.9 * 1073741824))))
        self.assertEqual(p.returncode, 2); self.assertIn("21G free (rounded down)", p.stderr)
        self.assertIn("df --output=avail -B1", (self.d / "calls").read_text())

    def test_check_mode_runs_the_disk_checks_too(self):
        (self.d / "state" / "211.bigdisk").touch()
        p = self.strike("211:disk-fill", check=True)
        self.assertEqual(p.returncode, 2); self.assertIn("over the 2G cap", p.stderr)

    def test_other_faults_skip_the_disk_checks(self):
        p = self.strike("211:cpu-burn", env=dict(self.env, FREE_G="1"))
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_a_starved_decoy_is_restarted_by_the_undo(self):
        self.assertEqual(self.strike("213:mem-exhaust").returncode, 0)
        (self.d / "state" / "213.stuck").touch()
        env = dict(self.env)
        u = subprocess.run(["sh", "-c", f"sed 's/sleep 5/sleep 0/' {self.d}/villain-undo.sh > {self.d}/u.sh && sh {self.d}/u.sh 213"],
                           capture_output=True, text=True, env=env)
        self.assertEqual(u.returncode, 0, u.stderr)
        calls = (self.d / "calls").read_text()
        self.assertIn("pct stop 213", calls); self.assertIn("pct start 213", calls)
        self.assertNotIn("213.load", self.state())

    def test_a_failed_fstrim_does_not_fail_the_undo(self):
        self.assertEqual(self.strike("211:disk-fill").returncode, 0)
        (self.d / "state" / "fstrimfail").touch()
        u = self.run_script("villain-undo.sh", "211")
        self.assertEqual(u.returncode, 0, u.stderr)
        self.assertIn("fstrim failed", (self.d / "log").read_text())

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

class RealLoad(unittest.TestCase):
    """Bane's and Ultron's load launcher and the undo's cleanup, run for real with a short body."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.d)

    def _clean(self, pidf):
        undo = (FILES / "villain-undo.sh").read_text()
        clean = next(l for l in undo.splitlines() if l.startswith("clean='"))[len("clean='"):-1]
        return (clean.replace("/run/villain-load.pid", str(pidf)).replace("/run/villain-hold.pid", str(self.d / "h"))
                .replace("/etc/apt/apt.conf.d/99villain", str(self.d / "x")).replace("/var/villain-fill", str(self.d / "f")))

    def test_each_real_body_runs_as_a_named_group_and_the_cleanup_ends_all_of_it(self):
        strike = (FILES / "villain-strike.sh").read_text()
        launch = re.search(r"pct exec \"\$v\" -- sh -c '(rm -f /run/villain-load.pid; setsid[^']*)' \"\$body\"", strike).group(1)
        bodies = dict(re.findall(r"^\s+(cpu-burn|mem-squeeze|mem-exhaust)\) body='(.*)' ;;$", strike, re.M))
        self.assertEqual(sorted(bodies), ["cpu-burn", "mem-exhaust", "mem-squeeze"])
        pidf = self.d / "load.pid"
        for shell in ("sh", "bash"):  # the name must survive a shell that tail-execs its last command
            for fault, body in bodies.items():
                with self.subTest(shell=shell, fault=fault):
                    small = body.replace("200*1024*1024", "2*1024*1024").replace("400*1024*1024", "4*1024*1024")
                    self.assertNotIn("00*1024*1024", small, "every size was scaled down for CI")
                    run_launch = launch.replace("/run/villain-load.pid", str(pidf)).replace("setsid sh -c", f"setsid {shell} -c")
                    r = subprocess.run(["sh", "-c", run_launch, small], capture_output=True, text=True, timeout=20)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    pid = int(pidf.read_text())
                    time.sleep(0.5)
                    self.assertIn(b"villain-load", Path(f"/proc/{pid}/cmdline").read_bytes(), "the leader keeps its name")
                    self.assertEqual(os.getpgid(pid), pid, "the load leads its own process group")
                    members = [int(x) for x in os.listdir("/proc") if x.isdigit() and self._pgid(int(x)) == pid]
                    r = subprocess.run(["sh", "-c", self._clean(pidf)], capture_output=True, text=True, timeout=30)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertIn("the load was still running", r.stdout)
                    time.sleep(0.5)
                    self.assertFalse(pidf.exists())
                    alive = [m for m in members if Path(f"/proc/{m}").exists() and self._state(m) not in ("Z", "gone")]
                    self.assertEqual(alive, [], "every process in the group ended")

    def test_mem_squeeze_holds_about_its_size_not_double(self):
        strike = (FILES / "villain-strike.sh").read_text()
        body = re.search(r"mem-squeeze\) body='(.*)' ;;", strike).group(1).replace("200*1024*1024", "20*1024*1024")
        p = subprocess.Popen(["sh", "-c", body.replace("sleep 1200", "sleep 3")])
        time.sleep(1.5)
        kids = [int(x) for x in os.listdir("/proc") if x.isdigit() and self._ppid(int(x)) == p.pid]
        hwm = max(int(next(l for l in Path(f"/proc/{k}/status").read_text().splitlines() if l.startswith("VmHWM")).split()[1])
                  for k in kids)
        p.wait()
        self.assertLess(hwm, 34 * 1024, f"20 MiB asked, {hwm} kB held: the string must not be copied")

    def test_the_cleanup_leaves_a_process_not_named_villain_load(self):
        p = subprocess.Popen(["sleep", "30"])
        pidf = self.d / "load.pid"; pidf.write_text(str(p.pid))
        r = subprocess.run(["sh", "-c", self._clean(pidf)], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(p.poll(), "a reused pid that is not the load is never killed")
        self.assertIn("the load had already ended", r.stdout)
        p.kill(); p.wait()

    @staticmethod
    def _stat(pid):
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        except OSError:
            return None

    def _ppid(self, pid):
        st = self._stat(pid)
        return int(st[1]) if st else None

    def _pgid(self, pid):
        st = self._stat(pid)
        return int(st[2]) if st else None

    def _state(self, pid):
        st = self._stat(pid)
        return st[0] if st else "gone"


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
        clean = (clean.replace("/run/villain-hold.pid", str(pidf)).replace("/etc/apt/apt.conf.d/99villain", str(self.d / "x"))
                 .replace("/var/villain-fill", str(self.d / "fill")).replace("/run/villain-load.pid", str(self.d / "load.pid")))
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
