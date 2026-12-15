#!/usr/bin/env python3
"""Tests for scripts/villain/guard.py (PET-954). Offline; run: python3 scripts/test-villain-guard.py"""
import subprocess, sys, tempfile, unittest
from pathlib import Path

G = Path(__file__).resolve().parent / "villain" / "guard.py"
NOON = "2026-11-19T12:00:00-05:00"


def run(rows, *args, now=NOON):
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write("\n".join(rows) + "\n")
    p = subprocess.run([sys.executable, str(G), "check", *args, "--targets", f.name, "--now", now],
                       capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


GOTHAM = [f"dc {900+i} gotham-{i} pve03 decoy" for i in range(1, 5)]
MARVEL = [f"marvel {950+i} titan-{i} pve03 decoy" for i in range(1, 5)]


class T(unittest.TestCase):
    def test_empty_list_refuses(self):
        rc, out = run([], "joker")
        self.assertEqual(rc, 1); self.assertIn("no usable targets", out)

    def test_joker_picks_one_and_is_replayable(self):
        a = run(GOTHAM, "joker", "--seed", "7"); b = run(GOTHAM, "joker", "--seed", "7")
        self.assertEqual(a, b); self.assertEqual(a[1].count("victim "), 1)

    def test_thanos_takes_half_rounded_down(self):
        rc, out = run(MARVEL, "thanos", "--seed", "1")
        self.assertEqual(rc, 0); self.assertEqual(out.count("victim "), 2)
        rc, out = run(MARVEL[:3], "thanos", "--seed", "1")
        self.assertEqual(out.count("victim "), 1)

    def test_thanos_refuses_group_of_one_and_missing_group(self):
        self.assertEqual(run(GOTHAM[:1], "thanos", "--group", "dc")[0], 1)
        self.assertEqual(run(MARVEL[:1], "thanos")[0], 1)

    def test_thanos_snaps_half_of_marvel_only(self):
        rc, out = run(GOTHAM + MARVEL, "thanos", "--seed", "3")
        self.assertEqual(rc, 0); self.assertEqual(out.count("victim "), 2)
        self.assertNotIn("gotham-", out)

    def test_joker_stays_in_dc(self):
        rc, out = run(GOTHAM + MARVEL, "joker", "--seed", "5")
        self.assertIn("gotham-", out); self.assertNotIn("titan-", out)

    def test_bane_hits_one_dc_decoy_with_a_load_fault(self):
        seen = set()
        for seed in range(12):
            rc, out = run(GOTHAM + MARVEL, "bane", "--seed", str(seed))
            self.assertEqual(rc, 0, out); self.assertEqual(out.count("victim "), 1)
            self.assertIn("gotham-", out); self.assertNotIn("titan-", out)
            seen.add(out.split("fault ")[1].split()[0])
        self.assertEqual(seen, {"cpu-burn", "mem-squeeze"})

    def test_ultron_hits_one_marvel_decoy_with_an_exhaustion_fault(self):
        seen = set()
        for seed in range(12):
            rc, out = run(GOTHAM + MARVEL, "ultron", "--seed", str(seed))
            self.assertEqual(rc, 0, out); self.assertEqual(out.count("victim "), 1)
            self.assertIn("titan-", out); self.assertNotIn("gotham-", out)
            seen.add(out.split("fault ")[1].split()[0])
        self.assertEqual(seen, {"disk-fill", "mem-exhaust"})

    def test_bane_and_ultron_are_replayable_and_respect_quiet_hours(self):
        for v in ("bane", "ultron"):
            self.assertEqual(run(GOTHAM + MARVEL, v, "--seed", "9"), run(GOTHAM + MARVEL, v, "--seed", "9"))
            rc, out = run(GOTHAM + MARVEL, v, now="2026-11-19T02:30:00-05:00")
            self.assertEqual(rc, 1); self.assertIn("quiet hours", out)

    def test_denylist_and_tier(self):
        rc, out = run(["core 223 vault pve03 decoy", "core 250 x pve03 prod"], "joker")
        self.assertEqual(rc, 1); self.assertIn("denied 2", out)

    def test_gateway_214_is_denied_even_when_listed(self):
        rc, out = run(["core 214 decoy-gw-214 pve03 decoy"], "joker")
        self.assertEqual(rc, 1); self.assertIn("denied 1", out)

    def test_quiet_hours(self):
        rc, out = run(GOTHAM, "joker", now="2026-11-19T02:45:00-05:00")
        self.assertEqual(rc, 1); self.assertIn("quiet hours", out)

    def test_dry_run_names_where_the_switch_is_read(self):
        rc, out = run(GOTHAM, "joker", "--seed", "1")
        self.assertIn("preflight", out); self.assertIn("nothing was touched", out)

    def test_unknown_group_is_rejected(self):
        rc, out = run(GOTHAM, "joker", "--group", "gotham; rm")
        self.assertEqual(rc, 2); self.assertIn("--group must be one of", out)

    def test_json_is_parseable_and_undo_list_covers_all(self):
        import json
        rc, out = run(GOTHAM + MARVEL, "joker", "--seed", "2", "--json")
        d = json.loads(out); self.assertEqual(d["seed"], 2); self.assertEqual(len(d["victims"]), 1)
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write("\n".join(GOTHAM + MARVEL) + "\n")
        p = subprocess.run([sys.executable, str(G), "undo-list", "--json", "--targets", f.name,
                            "--now", "2026-11-19T02:45:00-05:00"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0); self.assertEqual(len(json.loads(p.stdout)["victims"]), 8)

    def test_malformed_line_refuses(self):
        self.assertEqual(run(["gotham x y"], "joker")[0], 1)


def load_guard():
    import importlib.util
    spec = importlib.util.spec_from_file_location("guard", G)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m


def kuma(*monitors):
    """monitors: (id, name, last status) tuples."""
    status = {"publicGroupList": [{"monitorList": [{"id": i, "name": n} for i, n, _ in monitors]}]}
    beats = {"heartbeatList": {str(i): [{"time": "2026-12-11 12:00:00", "status": 1},
                                        {"time": "2026-12-11 12:00:20", "status": st}]
                               for i, _, st in monitors}}
    return status, beats


class Live(unittest.TestCase):
    """switch and preflight, with GitHub and Kuma faked in-process. No flag can fake them."""

    def call(self, m, *argv):
        import contextlib, io
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = m.main(list(argv) + ["--now", NOON])
        return rc, out.getvalue()

    def guard(self, switch, monitors=None, kuma_error=None):
        m = load_guard()
        def rs():
            if isinstance(switch, Exception):
                raise switch
            return switch
        m.read_switch = rs
        def rk():
            if kuma_error:
                raise m.Refused(kuma_error)
            return kuma(*(monitors or []))
        m.read_kuma = rk
        return m

    def test_switch_on_only_for_exact_true(self):
        self.assertEqual(self.call(self.guard("true"), "switch")[0], 0)
        for v in ("", "false", "TRUE", "yes"):
            self.assertEqual(self.call(self.guard(v), "switch")[0], 1, v)

    def test_switch_read_failure_refuses(self):
        m = self.guard(None); m.read_switch = lambda: (_ for _ in ()).throw(m.Refused("gh exited 1"))
        rc, out = self.call(m, "switch")
        self.assertEqual(rc, 1); self.assertIn("REFUSED", out)

    def test_preflight_refuses_with_switch_off(self):
        rc, out = self.call(self.guard("", [(1, "vault", 1)]), "preflight")
        self.assertEqual(rc, 1); self.assertIn("kill switch is off", out)

    def test_preflight_refuses_when_a_real_monitor_is_down(self):
        rc, out = self.call(self.guard("true", [(1, "vault", 1), (2, "sonarr", 0), (3, "decoy-dc-215", 0)]),
                            "preflight")
        self.assertEqual(rc, 1); self.assertIn("1 of 2 non-decoy", out); self.assertIn("sonarr", out)
        self.assertNotIn("decoy-dc-215", out.split("down:")[-1])

    def test_preflight_counts_pending_as_down_and_maintenance_as_not(self):
        self.assertEqual(self.call(self.guard("true", [(1, "vault", 2)]), "preflight")[0], 1)
        self.assertEqual(self.call(self.guard("true", [(1, "vault", 3)]), "preflight")[0], 0)

    def test_preflight_ok_says_what_it_read(self):
        rc, out = self.call(self.guard("true", [(1, "vault", 1), (2, "decoy-dc-215", 0)]), "preflight")
        self.assertEqual(rc, 0); self.assertIn("read 2 monitors, 1 non-decoy, 0 down", out)

    def test_preflight_refuses_an_empty_kuma_read(self):
        rc, out = self.call(self.guard("true", []), "preflight")
        self.assertEqual(rc, 1); self.assertIn("nothing was examined", out)

    def test_preflight_refuses_a_failed_kuma_read(self):
        rc, out = self.call(self.guard("true", kuma_error="could not read Kuma: timed out"), "preflight")
        self.assertEqual(rc, 1); self.assertIn("could not read Kuma", out)

    def test_preflight_refuses_in_quiet_hours(self):
        m = self.guard("true", [(1, "vault", 1)])
        import contextlib, io
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            rc = m.main(["preflight", "--now", "2026-11-19T02:45:00-05:00"])
        self.assertEqual(rc, 1); self.assertIn("quiet hours", out.getvalue())

    def snapshot(self, value, monitors, marker="1"):
        import os
        from unittest import mock
        m = load_guard()
        m.read_kuma = lambda: kuma(*monitors)
        env = dict(os.environ)
        env.pop("VILLAINS_SWITCH_SNAPSHOT", None); env.pop("LAB_ACTION_VILLAIN", None)
        if value is not None:
            env["VILLAINS_SWITCH_SNAPSHOT"] = value
        if marker is not None:
            env["LAB_ACTION_VILLAIN"] = marker
        def no_gh(*a, **k):
            raise AssertionError("the guard called gh while a snapshot was set")
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(m.subprocess, "run", no_gh if (value is not None and marker == "1") else self.fake_gh):
            return self.call(m, "preflight")

    def fake_gh(self, argv, **k):
        self.gh_calls.append(argv)
        from types import SimpleNamespace
        return SimpleNamespace(returncode=0, stdout="false\n", stderr="")

    def setUp(self):
        self.gh_calls = []

    def test_snapshot_without_the_marker_is_ignored(self):
        rc, out = self.snapshot("true", [(1, "vault", 1)], marker=None)
        self.assertEqual(rc, 1); self.assertIn("kill switch is off", out)
        self.assertEqual(len(self.gh_calls), 1); self.assertIn("gh", self.gh_calls[0][0])

    def test_snapshot_true_passes_without_calling_gh(self):
        rc, out = self.snapshot("true", [(1, "vault", 1)])
        self.assertEqual(rc, 0); self.assertIn("from the job-start snapshot", out)

    def test_snapshot_empty_means_off(self):
        rc, out = self.snapshot("", [(1, "vault", 1)])
        self.assertEqual(rc, 1); self.assertIn("kill switch is off", out); self.assertIn("(not set)", out)

    def test_snapshot_must_be_exact_true(self):
        for v in ("True", "TRUE", "yes", "1", "true-ish"):
            rc, out = self.snapshot(v, [(1, "vault", 1)])
            self.assertEqual(rc, 1, v); self.assertIn("kill switch is off", out)

    def test_snapshot_trims_whitespace(self):
        self.assertEqual(self.snapshot(" true\n", [(1, "vault", 1)])[0], 0)

    def test_check_json_names_the_universe(self):
        import json
        rc, out = run(GOTHAM + MARVEL, "thanos", "--seed", "2", "--json")
        self.assertEqual(json.loads(out)["group"], "marvel")


if __name__ == "__main__":
    unittest.main()
