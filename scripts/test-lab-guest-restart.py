#!/usr/bin/env python3
"""Tests for scripts/lab-guest-restart.py (PET-1069). Offline: fake ssh, fake Kuma, no sleep.
Run: python3 scripts/test-lab-guest-restart.py"""
import contextlib
import importlib.util
import io
import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
NOON = datetime(2026, 12, 19, 17, 0, tzinfo=timezone.utc)
DOWN3 = [("2026-12-19 16:58:00", 0), ("2026-12-19 16:58:40", 0), ("2026-12-19 16:59:20", 0)]


def load():
    spec = importlib.util.spec_from_file_location("restart", HERE / "lab-guest-restart.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def kuma(rows):
    status = {"publicGroupList": [{"monitorList": [{"id": i, "name": n} for i, n, _ in rows]}]}
    beats = {"heartbeatList": {str(i): [{"time": t, "status": s} for t, s in b] for i, _, b in rows}}
    return status, beats


class Lab:
    """A fake node and Kuma. The monitor comes up after the guest starts, unless never_up."""

    def __init__(self, m, beats=None, others=None, running=True, timer=False, recent=False, never_up=False,
                 start_fails=False, timer_stop_fails=False, find_rc=0, find_out=None, node="192.168.50.10", flap=False, shutdown_fails=False):
        self.m, self.calls, self.running, self.timer, self.recent = m, [], running, timer, recent
        self.beats = list(beats if beats is not None else DOWN3)
        self.others = others if others is not None else [(2, "vault", [("2026-12-19 16:59:00", 1)])]
        self.never_up, self.start_fails, self.timer_stop_fails, self.clock = never_up, start_fails, timer_stop_fails, 0
        self.find_rc, self.find_out, self.node, self.flap, self.shutdown_fails, self.ups = find_rc, find_out, node, flap, shutdown_fails, 0
        b = m.B
        b.utcnow = lambda: NOON + timedelta(seconds=self.clock)
        b.ssh = self.ssh
        b.G.read_kuma = self.read_kuma
        b.time = SimpleNamespace(sleep=self.sleep, monotonic=lambda: self.clock)
        b.stamp = lambda: f"2026-12-19T17:{self.clock // 60:02d}:{self.clock % 60:02d}Z"

    def sleep(self, s):
        self.clock += int(s)
        t = f"2026-12-19 17:{self.clock // 60:02d}:{self.clock % 60:02d}"
        up = self.running and not self.never_up
        if self.flap and up:
            self.ups += 1
            up = self.ups == 1
        self.beats.append((t, 1 if up else 0))

    def read_kuma(self):
        return kuma([(1, "bazarr", self.beats)] + self.others)

    def ssh(self, node, cmd, check=True):
        self.calls.append((node, cmd))
        rc, out = 0, ""
        if cmd.startswith("pct status"):
            rc, out = (0, "status: running" if self.running else "status: stopped") if node == self.node else (2, "")
        elif "is-active --quiet lab-bounce" in cmd:
            rc = 0 if self.timer else 3
        elif cmd.startswith("test -d "):  # the marker read
            rc, out = (self.find_rc, self.find_out if self.find_out is not None else ("1" if self.recent else "0"))
        elif cmd.startswith("systemd-run"):
            self.timer = True
        elif cmd.startswith("pct shutdown"):
            if self.shutdown_fails:
                rc = 255
            else:
                self.running = False
        elif cmd.startswith("pct start"):
            if self.start_fails:
                rc = 1
            elif self.running:
                rc = 255
            else:
                self.running = True
        elif cmd.startswith("systemctl stop lab-bounce"):
            if self.timer_stop_fails:
                rc = 255
            else:
                self.timer = False
        if check and rc != 0:
            raise self.m.Refused(f"`{cmd}` on {node} exited {rc}")
        return SimpleNamespace(returncode=rc, stdout=out, stderr="")

    def changed(self):
        return [c for _, c in self.calls if c.startswith(("pct shutdown", "pct start", "systemd-run", "mkdir"))]


def run(m, *argv, quiet=False):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        m.G.in_quiet_hours = lambda now: quiet
        rc = m.main(list(argv))
    return rc, out.getvalue()


class T(unittest.TestCase):
    def test_a_vmid_outside_the_table_is_refused(self):
        m = load(); lab = Lab(m)
        rc, _ = run(m, "apply", "223")
        self.assertEqual(rc, 2); self.assertEqual(lab.calls, [])

    def test_check_on_a_down_guest_changes_nothing(self):
        m = load(); lab = Lab(m)
        rc, out = run(m, "check", "222")
        self.assertEqual(rc, 0, out); self.assertIn("restart check 222 bazarr: preflight ok", out)
        self.assertEqual(lab.changed(), [])

    def test_refuses_each_case_and_changes_nothing(self):
        cases = {
            "a monitor that is up": dict(beats=[("2026-12-19 16:59:20", 1)]),
            "fewer than three down beats": dict(beats=[("2026-12-19 16:58:40", 1), ("2026-12-19 16:59:20", 0)]),
            "a blip, one down among up beats": dict(beats=[("2026-12-19 16:58:00", 0), ("2026-12-19 16:58:40", 1), ("2026-12-19 16:59:20", 0)]),
            "maintenance": dict(beats=[("2026-12-19 16:59:20", 3)]),
            "a stale newest beat": dict(beats=[("2026-12-19 16:40:00", 0), ("2026-12-19 16:41:00", 0), ("2026-12-19 16:42:00", 0)]),
            "three monitors down": dict(others=[(2, "vault", [("2026-12-19 16:59:00", 0)]), (3, "plex", [("2026-12-19 16:59:00", 0)])]),
            "an armed dead-man": dict(timer=True),
            "a restart in the last 30 minutes": dict(recent=True),
        }
        for label, kw in cases.items():
            for mode in ("check", "apply"):
                with self.subTest(case=label, mode=mode):
                    m = load(); lab = Lab(m, **kw)
                    rc, out = run(m, mode, "222")
                    self.assertEqual(rc, 1, out); self.assertIn(f"restart {mode} 222: refused, nothing changed", out)
                    self.assertEqual(lab.changed(), [])

    def test_an_unreadable_marker_refuses_and_a_missing_directory_does_not(self):
        for label, kw, want in (("ssh dropped", dict(find_rc=255, find_out=""), 1), ("find failed", dict(find_rc=8, find_out=""), 1), ("garbage output", dict(find_out="boom"), 1), ("no marker directory", dict(find_rc=7, find_out=""), 0)):
            with self.subTest(case=label):
                m = load(); lab = Lab(m, **kw)
                rc, out = run(m, "check", "222")
                self.assertEqual(rc, want, out)
                if want:
                    self.assertIn("could not read the restart marker", out); self.assertEqual(lab.changed(), [])

    def test_the_marker_command_keeps_a_find_failure_apart_from_the_count(self):
        """Runs the real remote command in bash, with a real directory and a find that fails."""
        import os, subprocess, tempfile
        m = load()
        with tempfile.TemporaryDirectory() as d:
            def go(gap_dir, path=None):
                env = dict(os.environ, **({"PATH": path} if path else {}))
                p = subprocess.run(["bash", "-c", m.marker_cmd("222", gap_dir)], capture_output=True, text=True, env=env)
                return p.returncode, p.stdout.strip()
            self.assertEqual(go(os.path.join(d, "none"))[0], 7)
            os.mkdir(os.path.join(d, "gap"))
            self.assertEqual(go(os.path.join(d, "gap")), (0, "0"))
            Path(d, "gap", "222").touch()
            self.assertEqual(go(os.path.join(d, "gap")), (0, "1"))
            os.utime(os.path.join(d, "gap", "222"), (0, 0))
            self.assertEqual(go(os.path.join(d, "gap")), (0, "0"))
            bindir = os.path.join(d, "bin"); os.mkdir(bindir)
            fake = os.path.join(bindir, "find"); Path(fake).write_text("#!/bin/sh\necho 'find: cannot read' >&2\nexit 1\n"); os.chmod(fake, 0o755)
            rc, out = go(os.path.join(d, "gap"), path=bindir + os.pathsep + os.environ["PATH"])
            self.assertEqual((rc, out), (8, ""))

    def test_the_guest_on_another_node_is_found(self):
        m = load(); lab = Lab(m, node="192.168.50.11")
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 0, out); self.assertTrue(all(n == "192.168.50.11" for n, c in lab.calls if c.startswith(("pct shutdown", "pct start", "systemd-run"))))

    def test_no_node_holding_the_guest_refuses(self):
        m = load(); lab = Lab(m, node="10.9.9.9")
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertIn("refused, nothing changed", out); self.assertEqual(lab.changed(), [])

    def test_a_pending_beat_among_the_last_three_is_not_an_outage(self):
        m = load(); lab = Lab(m, beats=[("2026-12-19 16:58:00", 0), ("2026-12-19 16:58:40", 2), ("2026-12-19 16:59:20", 0)])
        rc, out = run(m, "check", "222")
        self.assertEqual(rc, 1); self.assertEqual(lab.changed(), [])

    def test_shutdown_is_forced_and_the_marker_is_written_first(self):
        m = load(); lab = Lab(m)
        run(m, "apply", "222")
        cmds = lab.changed()
        self.assertTrue(cmds[0].startswith("mkdir -p /run/lab-restart && touch /run/lab-restart/222"))
        self.assertTrue(any(c.startswith("pct shutdown 222 --timeout 60 --forceStop 1") for c in cmds))

    def test_a_failed_shutdown_leaves_the_dead_man_armed_and_says_so(self):
        m = load(); lab = Lab(m, shutdown_fails=True)
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertIn("restart apply 222: failed;", out); self.assertIn("dead-man armed: yes", out); self.assertTrue(lab.timer)

    def test_one_up_beat_then_down_again_is_not_a_repair(self):
        m = load(); lab = Lab(m, flap=True)
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1, out); self.assertIn("the restart did not repair it", out)

    def test_quiet_hours_refuse(self):
        m = load(); lab = Lab(m)
        rc, out = run(m, "apply", "222", quiet=True)
        self.assertEqual(rc, 1); self.assertIn("quiet hours", out); self.assertEqual(lab.calls, [])

    def test_one_other_monitor_down_does_not_block(self):
        m = load(); lab = Lab(m, others=[(2, "vault", [("2026-12-19 16:59:00", 0)])])
        rc, out = run(m, "check", "222")
        self.assertEqual(rc, 0, out)

    def test_apply_arms_first_then_restarts_and_scores(self):
        m = load(); lab = Lab(m)
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 0, out)
        order = [c.split()[0:2] for c in lab.changed()] + [["systemctl", "stop"]]
        self.assertEqual([o[0] for o in order], ["mkdir", "systemd-run", "pct", "pct", "systemctl"])
        self.assertEqual(lab.changed()[2].split()[1], "shutdown"); self.assertEqual(lab.changed()[3].split()[1], "start")
        self.assertIn("restart apply 222 bazarr: started", out); self.assertIn("Kuma shows it up again", out)
        self.assertFalse(lab.timer)

    def test_a_stopped_guest_is_started_without_a_shutdown(self):
        m = load(); lab = Lab(m, running=False)
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 0, out)
        self.assertFalse(any(c.startswith("pct shutdown") for c in lab.changed())); self.assertFalse(lab.timer)

    def test_a_guest_that_runs_with_its_monitor_still_down_exits_nonzero(self):
        m = load(); lab = Lab(m, never_up=True)
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertIn("the restart did not repair it", out); self.assertFalse(lab.timer)

    def test_a_failed_start_keeps_the_dead_man_and_reads_the_state_back(self):
        m = load(); lab = Lab(m, start_fails=True)
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertIn("restart apply 222: failed;", out); self.assertIn("dead-man armed: yes", out)
        self.assertTrue(lab.timer)

    def test_a_dead_man_that_will_not_stop_is_a_failure(self):
        m = load(); lab = Lab(m, timer_stop_fails=True)
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertIn("restart apply 222: failed;", out); self.assertIn("dead-man armed: yes", out)
        self.assertTrue(lab.timer)

    def test_every_summary_line_has_the_shape_lab_action_requires(self):
        sh = (HERE / "lab-action.sh").read_text()
        re_tail = re.search(r'SUMMARY="\^restart \$RESTART_MODE (.*)" ;;', sh).group(1)
        for mode, line in (("check", "restart check 222 bazarr: preflight ok; nothing changed"),
                           ("apply", "restart apply 222 bazarr: started 2026-12-19T17:01:00Z, Kuma shows it up again"),
                           ("apply", "restart apply 222 bazarr: started 2026-12-19T17:01:00Z, but Kuma still shows it down after 300 s; the restart did not repair it"),
                           ("apply", "restart apply 222: refused, nothing changed"),
                           ("apply", "restart apply 222: failed; guest running: unknown; dead-man armed: yes"),
                           ("check", "restart check 222: failed in the preflight, nothing changed")):
            self.assertRegex(line, f"^restart {mode} {re_tail}")


if __name__ == "__main__":
    unittest.main()
