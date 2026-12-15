#!/usr/bin/env python3
"""Tests for scripts/lab-guest-bounce.py (PET-954). Offline: fake ssh, fake Kuma, no sleep.
Run: python3 scripts/test-lab-guest-bounce.py"""
import contextlib
import importlib.util
import io
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

P = Path(__file__).resolve().parent / "lab-guest-bounce.py"
NOON = datetime(2026, 12, 19, 17, 0, tzinfo=timezone.utc)


def load():
    spec = importlib.util.spec_from_file_location("bounce", P)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def kuma(rows):
    """rows: (id, name, [(time, status), ...])"""
    status = {"publicGroupList": [{"monitorList": [{"id": i, "name": n} for i, n, _ in rows]}]}
    beats = {"heartbeatList": {str(i): [{"time": t, "status": s} for t, s in b] for i, _, b in rows}}
    return status, beats


class Lab:
    """A fake node and a fake Kuma that follow the guest's state."""

    def __init__(self, m, others=None, bazarr_status=1, running_on="192.168.50.10", timer=False,
                 kuma_sees_down=True, start_fails=False):
        self.m, self.calls, self.running_on, self.timer = m, [], running_on, timer
        self.running, self.beats = True, [("2026-12-19 16:59:00", bazarr_status)]
        self.others = others if others is not None else [(2, "vault", [("2026-12-19 16:59:00", 1)])]
        self.kuma_sees_down, self.start_fails, self.clock = kuma_sees_down, start_fails, 0
        m.ssh = self.ssh
        m.G.read_kuma = self.read_kuma
        m.time = SimpleNamespace(sleep=self.sleep, monotonic=lambda: self.clock)
        m.stamp = lambda: f"2026-12-19T17:{self.clock // 60:02d}:{self.clock % 60:02d}Z"

    def sleep(self, s):
        self.clock += int(s)
        t = f"2026-12-19 17:{self.clock // 60:02d}:{self.clock % 60:02d}"
        self.beats.append((t, 1 if self.running else (0 if self.kuma_sees_down else 1)))

    def read_kuma(self):
        return kuma([(1, "bazarr", self.beats)] + self.others)

    def ssh(self, node, cmd, check=True):
        self.calls.append((node, cmd))
        rc, out, err = 0, "", ""
        if cmd.startswith("pct status"):
            rc, out = (0, "status: running" if self.running else "status: stopped") if node == self.running_on else (2, "")
        elif "is-active --quiet lab-bounce" in cmd:
            rc = 0 if self.timer else 3
        elif cmd.startswith("systemd-run"):
            self.timer = True
        elif cmd.startswith("pct shutdown"):
            self.running = False
        elif cmd.startswith("pct start"):
            if self.start_fails:
                rc, err = 1, "boom"
            else:
                self.running = True
        elif cmd.startswith("systemctl stop lab-bounce"):
            self.timer = False
        if check and rc != 0:
            raise self.m.Refused(f"`{cmd}` on {node} exited {rc}")
        return SimpleNamespace(returncode=rc, stdout=out, stderr=err)


def run(m, *argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        m.G.in_quiet_hours = lambda now: False
        rc = m.main(list(argv))
    return rc, out.getvalue()


class T(unittest.TestCase):
    def test_a_vmid_outside_the_table_is_refused(self):
        m = load(); lab = Lab(m)
        rc, out = run(m, "apply", "223")
        self.assertEqual(rc, 2); self.assertEqual(lab.calls, [])

    def test_check_changes_nothing(self):
        m = load(); lab = Lab(m)
        rc, out = run(m, "check", "222")
        self.assertEqual(rc, 0); self.assertIn("bounce check 222 bazarr: preflight ok", out)
        self.assertFalse(any(c[1].startswith(("pct shutdown", "pct start", "systemd-run")) for c in lab.calls))

    def test_apply_arms_first_then_bounces_and_scores(self):
        m = load(); lab = Lab(m)
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 0, out)
        cmds = [c[1].split()[0:2] for c in lab.calls if not c[1].startswith(("pct status", "systemctl is-active"))]
        self.assertEqual(cmds[0], ["systemd-run", "--collect"]); self.assertEqual(cmds[1], ["pct", "shutdown"])
        self.assertEqual(cmds[2], ["pct", "start"]); self.assertEqual(cmds[3], ["systemctl", "stop"])
        self.assertIn("Kuma saw it down: yes, up again", out); self.assertFalse(lab.timer)

    def test_a_down_kuma_never_saw_is_reported(self):
        m = load(); lab = Lab(m, kuma_sees_down=False)
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 0); self.assertIn("Kuma saw it down: no", out)

    def test_refuses_when_the_monitor_is_in_maintenance(self):
        m = load(); lab = Lab(m, bazarr_status=3)
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertIn("maintenance window", out)
        self.assertFalse(any(c[1].startswith("pct shutdown") for c in lab.calls))

    def test_refuses_when_the_monitor_is_down(self):
        m = load(); lab = Lab(m, bazarr_status=0)
        self.assertEqual(run(m, "apply", "222")[0], 1)

    def test_refuses_when_another_real_monitor_is_down(self):
        m = load(); lab = Lab(m, others=[(2, "vault", [("2026-12-19 16:59:00", 0)]), (3, "decoy-dc-215", [("2026-12-19 16:59:00", 0)])])
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertIn("vault", out); self.assertNotIn("decoy-dc-215", out.split("down:")[-1])

    def test_refuses_in_quiet_hours(self):
        m = load(); lab = Lab(m)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            m.G.in_quiet_hours = lambda now: True
            rc = m.main(["apply", "222"])
        self.assertEqual(rc, 1); self.assertIn("quiet hours", out.getvalue())

    def test_refuses_when_no_node_runs_the_guest(self):
        m = load(); lab = Lab(m, running_on="nowhere")
        self.assertEqual(run(m, "apply", "222")[0], 1)

    def test_refuses_with_a_timer_already_armed(self):
        m = load(); lab = Lab(m, timer=True)
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertIn("already armed", out)

    def test_a_failed_start_keeps_the_timer_and_fails(self):
        m = load(); lab = Lab(m, start_fails=True)
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertTrue(lab.timer); self.assertIn("the timer stays armed", out)

    def test_refuses_a_kuma_name_that_matches_twice_or_never(self):
        m = load(); lab = Lab(m, others=[(2, "bazarr", [("2026-12-19 16:59:00", 1)])])
        rc, out = run(m, "check", "222")
        self.assertEqual(rc, 1); self.assertIn("2 monitors named bazarr", out)

    def test_an_unexpected_error_mid_hold_still_starts_and_prints_a_summary(self):
        m = load(); lab = Lab(m)
        real = lab.sleep
        def boom(s):
            real(s)
            raise OSError("runner lost the node")
        m.time.sleep = boom
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertTrue(lab.running); self.assertFalse(lab.timer)
        self.assertIn("bounce apply 222: failed", out)


if __name__ == "__main__":
    unittest.main()
