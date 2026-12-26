#!/usr/bin/env python3
"""Offline tests for scripts/lab-node-reads.py and ansible/playbooks/files/restart-down-units.py (PET-1356)."""
import contextlib
import importlib.util
import io
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


R = load("reads", "scripts/lab-node-reads.py")
U = load("units", "ansible/playbooks/files/restart-down-units.py")
PCT = "VMID Status Lock Name\n246 running - ollama\n252 stopped - ollama2\n"


def call(fn, *a):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = fn(*a)
    return rc, out.getvalue() + err.getvalue()


class Reads(unittest.TestCase):
    def fake(self, table):
        def run(argv, timeout=60):
            for key, reply in table:
                if key in " ".join(argv):
                    return reply
            return 1, ""
        R.run = run

    def test_refuses_anything_off_the_list(self):
        for argv in ([], ["shell"], ["unit_state"], ["unit_state", "999"], ["unit_state", "246;id"], ["capacity", "x"]):
            self.assertEqual(call(R.main, argv)[0], 2, argv)

    def test_capacity(self):
        rows = [{"type": "node", "node": "pve02", "status": "online", "disk": 1, "maxdisk": 2, "mem": 1, "maxmem": 4},
                {"type": "lxc", "vmid": 246, "node": "pve01", "status": "running", "disk": 9, "maxdisk": 10, "mem": 1, "maxmem": 2}]
        self.fake([("pvesh get /cluster/resources", (0, json.dumps(rows)))])
        rc, out = call(R.main, ["capacity"])
        self.assertEqual(rc, 0)
        self.assertIn("ct 246 on pve01: disk=90%", out)
        self.assertIn("read 1 nodes, 0 storages, 1 containers (1 running)", out)

    def test_an_empty_cluster_is_a_failure(self):
        self.fake([("pvesh get", (0, "[]"))])
        self.assertEqual(call(R.main, ["capacity"])[0], 1)

    def test_backups_names_a_guest_with_none(self):
        self.fake([("--type vm", (0, json.dumps([{"vmid": 246}, {"vmid": 253}]))),
                   ("--type node", (0, json.dumps([{"node": "pve02", "status": "online"}]))),
                   ("/storage/s1/content", (0, json.dumps([{"volid": "a", "vmid": 246, "ctime": 1, "size": 2**30}]))),
                   ("/nodes/pve02/storage", (0, json.dumps([{"storage": "s1", "active": 1}])))])
        rc, out = call(R.main, ["backups"])
        self.assertEqual(rc, 0)
        self.assertIn("guest 253: none found in the storages read", out)
        self.assertIn("1 of 2 guests have one", out)

    def test_unit_state_prints_a_count_and_no_journal_text(self):
        self.fake([("pct list", (0, PCT)),
                   ("systemctl show", (0, "LoadState=loaded\nActiveState=active\nSubState=running\nNRestarts=3")),
                   ("journalctl", (0, "secret one\nsecret two\n"))])
        rc, out = call(R.main, ["unit_state", "246"])
        self.assertEqual(rc, 0)
        self.assertIn("error_lines_24h=2", out)
        self.assertNotIn("secret", out)

    def test_unit_state_elsewhere_and_unread(self):
        self.fake([("pct list", (0, PCT))])
        self.assertEqual(call(R.main, ["unit_state", "252"])[0], 3)
        self.assertEqual(call(R.main, ["unit_state", "246"])[0], 1)

    def test_failed_units_counts_a_system_it_could_not_read(self):
        self.fake([("hostname", (0, "pve01")), ("pct list", (0, PCT.replace("246", "112"))), ("pct exec 112", (1, "")),
                   ("systemctl list-units", (0, "cups.service loaded failed failed x\n"))])
        rc, out = call(R.main, ["failed_units"])
        self.assertEqual(rc, 0)
        self.assertIn("ct 112: not read", out)
        self.assertIn("read 1 of 2 systems on pve01, 1 failed units", out)


class Faults(unittest.TestCase):
    """Each of these read green before review: a fault must exit 1."""

    def fake(self, table):
        Reads.fake(self, table)

    def test_a_gpu_node_with_no_driver(self):
        self.fake([("hostname", (0, "pve01"))])
        self.assertEqual(call(R.main, ["gpu"])[0], 1)

    def test_a_node_with_no_gpu_is_fine(self):
        self.fake([("hostname", (0, "pve02"))])
        self.assertEqual(call(R.main, ["gpu"])[0], 0)

    def test_an_unread_guest_with_systemd(self):
        self.fake([("hostname", (0, "pve01")), ("pct list", (0, PCT)), ("pct exec 246", (1, "")), ("systemctl", (0, ""))])
        self.assertEqual(call(R.main, ["failed_units"])[0], 1)

    def test_a_missing_unit(self):
        self.fake([("pct list", (0, PCT)), ("systemctl show", (0, "LoadState=not-found\nActiveState=inactive")),
                   ("journalctl", (0, ""))])
        self.assertEqual(call(R.main, ["unit_state", "246"])[0], 1)

    def test_backups_with_an_offline_node(self):
        self.fake([("--type vm", (0, json.dumps([{"vmid": 246}]))),
                   ("--type node", (0, json.dumps([{"node": "pve02", "status": "online"}, {"node": "pve01", "status": "offline"}]))),
                   ("/storage/s1/content", (0, json.dumps([{"volid": "a", "vmid": 246, "ctime": 1}]))),
                   ("/nodes/pve02/storage", (0, json.dumps([{"storage": "s1", "active": 1}])))])
        self.assertEqual(call(R.main, ["backups"])[0], 1)

    def test_the_task_that_runs_in_a_check_passes_check(self):
        # The guard does not parse the script, so pin the argument of the one task a check really runs.
        text = (ROOT / "ansible/playbooks/base/restart-down-units.yml").read_text()
        first = text.split("check_mode: false")[0]
        self.assertEqual(text.count("check_mode: false"), 1)
        self.assertIn("restart-down-units.py check\n", first)
        self.assertNotIn("restart-down-units.py apply", first)


class Restart(unittest.TestCase):
    def fake(self, active, enabled="enabled", after="active"):
        self.calls = []

        def run(argv, timeout=90):
            self.calls.append(argv)
            if argv[:2] == ["pct", "list"]:
                return 0, PCT
            verb = argv[-2]
            if verb == "is-enabled":
                return 0, enabled
            if verb == "restart":
                return 0, ""
            restarted = any(c[-2] == "restart" and c[-1] == argv[-1] for c in self.calls[:-1])
            return 0, after if restarted else active
        U.run = run
        U.time.sleep = lambda s: None

    def restarts(self):
        return [c[-1] for c in self.calls if "restart" in c]

    def test_check_restarts_nothing(self):
        self.fake("failed")
        rc, out = call(U.main, ["check"])
        self.assertEqual((rc, self.restarts()), (0, []))
        self.assertIn("would restart", out)

    def test_apply_restarts_only_down_units_on_running_guests(self):
        self.fake("failed")
        rc, out = call(U.main, ["apply"])
        self.assertEqual((rc, self.restarts()), (0, ["ollama", "whisper"]))
        self.assertIn("2 restarted, 0 still down", out)

    def test_healthy_or_disabled_units_are_left_alone(self):
        for active, enabled in (("active", "enabled"), ("inactive", "disabled")):
            self.fake(active, enabled)
            self.assertEqual((call(U.main, ["apply"])[0], self.restarts()), (0, []))

    def test_a_unit_that_stays_down_fails(self):
        self.fake("failed", after="failed")
        self.assertEqual(call(U.main, ["apply"])[0], 1)

    def test_no_data_service_is_listed(self):
        self.assertFalse({u for _, u in U.ROWS} & {"vault", "postgresql", "minio", "kafka", "clickhouse-server"})

    def test_refuses_other_arguments(self):
        self.assertEqual(call(U.main, ["apply", "246"])[0], 2)


if __name__ == "__main__":
    unittest.main()
