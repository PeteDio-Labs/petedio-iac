#!/usr/bin/env python3
"""Tests for scripts/lab-guest-bounce.py (PET-954). Offline: fake ssh, fake Kuma, no sleep.
Run: python3 scripts/test-lab-guest-bounce.py"""
import contextlib
import importlib.util
import io
import re
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

HERE = str(Path(__file__).resolve().parent)
P = Path(HERE) / "lab-guest-bounce.py"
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
                 kuma_sees_down=True, start_fails=False, shutdown_times_out=False, kuma_never_up=False,
                 timer_stop_fails=False):
        self.m, self.calls, self.running_on, self.timer = m, [], running_on, timer
        self.running, self.beats = True, [("2026-12-19 16:59:00", bazarr_status)]
        self.others = others if others is not None else [(2, "vault", [("2026-12-19 16:59:00", 1)])]
        self.kuma_sees_down, self.start_fails, self.clock = kuma_sees_down, start_fails, 0
        self.shutdown_times_out, self.kuma_never_up = shutdown_times_out, kuma_never_up
        self.timer_stop_fails = timer_stop_fails
        m.utcnow = lambda: NOON + timedelta(seconds=self.clock)
        m.ssh = self.ssh
        m.G.read_kuma = self.read_kuma
        m.time = SimpleNamespace(sleep=self.sleep, monotonic=lambda: self.clock)
        m.stamp = lambda: f"2026-12-19T17:{self.clock // 60:02d}:{self.clock % 60:02d}Z"

    def sleep(self, s):
        self.clock += int(s)
        t = f"2026-12-19 17:{self.clock // 60:02d}:{self.clock % 60:02d}"
        up = self.running and not self.kuma_never_up
        self.beats.append((t, 1 if up else (0 if self.kuma_sees_down else 1)))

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
            if self.shutdown_times_out:
                rc, err = 255, "shutdown timed out"
            else:
                self.running = False
        elif cmd.startswith("pct start"):
            if self.running:
                rc, err = 255, "CT 222 already running"
            elif self.start_fails:
                rc, err = 1, "boom"
            else:
                self.running = True
        elif cmd.startswith("systemctl stop lab-bounce"):
            if self.timer_stop_fails:
                rc, err = 255, "Connection closed"
            else:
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

    def test_a_shutdown_that_times_out_keeps_the_dead_man_armed(self):
        m = load(); lab = Lab(m, shutdown_times_out=True)
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertTrue(lab.timer)
        self.assertIn("bounce apply 222: failed; guest running: yes; dead-man armed: yes", out)
        self.assertNotIn("started 222", out)

    def test_a_failed_start_says_the_guest_is_down(self):
        m = load(); Lab(m, start_fails=True)
        rc, out = run(m, "apply", "222")
        self.assertIn("bounce apply 222: failed; guest running: no; dead-man armed: yes", out)
        self.assertNotIn("started 222", out)

    def test_kuma_never_up_again_fails_after_arming(self):
        m = load(); lab = Lab(m, kuma_never_up=True)
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertFalse(lab.timer); self.assertTrue(lab.running)
        self.assertIn("was not up in Kuma", out)
        self.assertIn("bounce apply 222: failed; guest running: yes; dead-man armed: no", out)

    def test_the_dead_man_is_armed_with_one_second_accuracy(self):
        m = load(); lab = Lab(m)
        run(m, "apply", "222")
        arm = [c for _, c in lab.calls if c.startswith("systemd-run")]
        self.assertEqual(len(arm), 1); self.assertIn("AccuracySec=1s", arm[0]); self.assertIn("--on-active=10min", arm[0])

    def test_refusals_say_nothing_changed(self):
        m = load(); Lab(m, timer=True)
        rc, out = run(m, "apply", "222")
        self.assertIn("bounce apply 222: refused, nothing changed", out)

    def test_a_hung_ssh_after_the_shutdown_reports_unknown_not_nothing_changed(self):
        m = load(); lab = Lab(m)
        real = lab.ssh
        def ssh(node, cmd, check=True):
            if cmd.startswith(("pct start", "pct status", "systemctl is-active")) and not lab.running:
                lab.calls.append((node, cmd))
                raise subprocess.TimeoutExpired(cmd, 180)
            return real(node, cmd, check)
        m.ssh = ssh
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertFalse(lab.running); self.assertTrue(lab.timer)
        self.assertIn("bounce apply 222: failed; guest running: unknown; dead-man armed: unknown", out)
        self.assertNotIn("nothing changed", out)

    def test_a_failed_arm_reads_the_state_back(self):
        m = load(); lab = Lab(m)
        real = lab.ssh
        def ssh(node, cmd, check=True):
            if cmd.startswith("systemd-run"):
                real(node, cmd, check)  # the timer was made, then the connection dropped
                raise subprocess.TimeoutExpired(cmd, 180)
            return real(node, cmd, check)
        m.ssh = ssh
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertTrue(lab.running)
        self.assertIn("bounce apply 222: failed; guest running: yes; dead-man armed: yes", out)
        self.assertFalse(any(c.startswith("pct shutdown") for _, c in lab.calls))

    def test_a_preflight_crash_says_nothing_changed(self):
        m = load(); Lab(m)
        def boom():
            raise OSError("Kuma unreachable")
        m.G.read_kuma = boom
        rc, out = run(m, "check", "222")
        self.assertEqual(rc, 1); self.assertIn("bounce check 222: failed in the preflight, nothing changed", out)

    def test_every_real_ending_matches_lab_action_summary_regex(self):
        src = Path(HERE, "lab-action.sh").read_text()
        tail = re.search(r'SUMMARY="\^bounce \$BOUNCE_MODE (.*)" ;;', src).group(1)
        cases = [("check", {}), ("apply", {}), ("apply", {"timer": True}), ("apply", {"start_fails": True})]
        def preflight_crash():
            raise OSError("x")
        for mode, kw in cases + [("check", "crash")]:
            m = load(); Lab(m, **(kw if isinstance(kw, dict) else {}))
            if kw == "crash":
                m.G.read_kuma = preflight_crash
            rc, out = run(m, mode, "222")
            last = [l for l in out.splitlines() if l.startswith("bounce ")][-1]
            self.assertRegex(last, rf"^bounce {mode} {tail}", msg=last)

    def test_a_dropped_ssh_exit_255_reads_unknown_not_no(self):
        m = load(); lab = Lab(m, start_fails=True)
        real = lab.ssh
        def ssh(node, cmd, check=True):
            if cmd.startswith(("pct status", "systemctl is-active")) and not lab.running:
                lab.calls.append((node, cmd))
                return SimpleNamespace(returncode=255, stdout="", stderr="Connection closed")
            return real(node, cmd, check)
        m.ssh = ssh
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertTrue(lab.timer)
        self.assertIn("bounce apply 222: failed; guest running: unknown; dead-man armed: unknown", out)

    def test_refuses_an_old_up_beat_from_a_paused_monitor(self):
        m = load(); lab = Lab(m)
        lab.beats = [("2026-12-19 14:00:00.123", 1)]
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertIn("is the monitor paused?", out)
        self.assertIn("refused, nothing changed", out)
        self.assertFalse(any(c.startswith(("systemd-run", "pct shutdown")) for _, c in lab.calls))

    def test_a_fresh_beat_with_milliseconds_passes(self):
        m = load(); lab = Lab(m)
        lab.beats = [("2026-12-19 16:59:41.517", 1)]
        rc, out = run(m, "check", "222")
        self.assertEqual(rc, 0, out)

    def test_a_timer_stop_that_fails_is_reported_not_passed(self):
        m = load(); lab = Lab(m, timer_stop_fails=True)
        rc, out = run(m, "apply", "222")
        self.assertEqual(rc, 1); self.assertTrue(lab.timer); self.assertTrue(lab.running)
        self.assertIn("the dead-man did not stop", out)
        self.assertIn("bounce apply 222: failed; guest running: yes; dead-man armed: yes", out)


if __name__ == "__main__":
    unittest.main()
