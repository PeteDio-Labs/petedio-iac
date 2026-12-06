#!/usr/bin/env python3
"""Tests for vault-config-watch-notify.py. Offline: no test calls GitHub. The fingerprint tests
feed it the real output of vault-config-watch.py, so a change to that output shows here."""
import contextlib
import datetime
import importlib.util
import io
import json
import os
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


n = load("n", "vault-config-watch-notify.py")
w = load("w", "vault-config-watch.py")
D = datetime.date
A, B = "a" * 64, "b" * 64


def res(rtype, attr, name, addr, backend=None):
    vals = {attr: name}
    if backend:
        vals["backend"] = backend
    return {"type": rtype, "mode": "managed", "address": addr, "values": vals}


def watch_output(policies=("p1",), jwt=("r1",), ssh=("s1",), live=None, changes=(), pad=0):
    """Run the real watch check and return what it prints."""
    rs = [res("vault_policy", "name", p, f"vault_policy.{p}") for p in policies]
    rs += [res("vault_policy", "name", f"pad{i}", f"vault_policy.pad{i}") for i in range(pad)]
    rs += [res("vault_jwt_auth_backend_role", "role_name", r, f"vault_jwt_auth_backend_role.{r}", "jwt-github") for r in jwt]
    rs += [res("vault_ssh_secret_backend_role", "name", r, f"vault_ssh_secret_backend_role.{r}", "ssh-client-signer") for r in ssh]
    rcs = [{"address": r["address"], "change": {"actions": ["no-op"]}} for r in rs]
    rcs += [{"address": a, "change": {"actions": ["update"]}} for a in changes]
    plan = {"planned_values": {"root_module": {"resources": rs}}, "resource_changes": rcs}
    have = {"policies": list(policies) + [f"pad{i}" for i in range(pad)], "jwt_roles": list(jwt), "ssh_roles": list(ssh)}
    have.update(live or {})
    with tempfile.TemporaryDirectory() as d:
        pp, lp = os.path.join(d, "p.json"), os.path.join(d, "l.json")
        for path, obj in ((pp, plan), (lp, have)):
            with open(path, "w") as fh:
                json.dump(obj, fh)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            w.check(pp, lp)
    return buf.getvalue()


class Fingerprint(unittest.TestCase):
    def test_the_fixture_is_the_real_watch_output(self):
        out = watch_output(live={"policies": ["p1", "x"]})
        self.assertIn("UNMANAGED  x", out)
        self.assertIn("vault-config-watch: FINDINGS.", out)
        self.assertIn("vault-config-watch: ok.", watch_output())

    def test_counts_do_not_change_it(self):
        a = watch_output(live={"policies": ["p1", "x"]})
        b = watch_output(live={"policies": ["p1", "x"] + [f"pad{i}" for i in range(5)]}, pad=5)
        self.assertNotEqual(a, b)
        self.assertEqual(n.fingerprint(a), n.fingerprint(b))

    def test_every_different_result_has_its_own_fingerprint(self):
        outs = {
            "ok": watch_output(),
            "unmanaged policy x": watch_output(live={"policies": ["p1", "x"]}),
            "unmanaged policy y": watch_output(live={"policies": ["p1", "y"]}),
            "unmanaged jwt role x": watch_output(live={"jwt_roles": ["r1", "x"]}),
            "unmanaged ssh role x": watch_output(live={"ssh_roles": ["s1", "x"]}),
            "unmanaged policy and jwt role x": watch_output(live={"policies": ["p1", "x"], "jwt_roles": ["r1", "x"]}),
            "missing policy": watch_output(live={"policies": []}),
            "missing jwt role": watch_output(live={"jwt_roles": []}),
            "changed": watch_output(changes=("vault_policy.p1",)),
            "changed other": watch_output(changes=("vault_policy.q",)),
            "unread policies": watch_output(live={"policies": None}),
            "unread jwt": watch_output(live={"jwt_roles": None}),
            "nothing printed": "",
            "init abort": "ABORT: terraform init failed.\n",
            "plan abort": "ABORT: terraform plan failed.\n",
            "crash": "Traceback (most recent call last):\n",
        }
        prints = {k: n.fingerprint(v) for k, v in outs.items()}
        same = prints.pop("crash") == prints["nothing printed"]
        self.assertTrue(same, "a crash with no result line reads as 'nothing printed'")
        self.assertEqual(len(set(prints.values())), len(prints), prints)


class Marker(unittest.TestCase):
    def test_reads_the_last_printed_marker_and_not_the_echoed_command(self):
        log = ("2026-12-06T14:23:29Z python3 scripts/vault-config-watch-notify.py sent watch.log\n"
               f"2026-12-06T14:23:29Z echo \"{n.SENT}$FP $DAY\"\n"
               f"2026-12-06T14:23:30Z {n.QUIET_MARK}{B} 2026-12-01\n"
               f"2026-12-06T14:23:31Z {n.SENT}{A} 2026-12-06\n")
        self.assertEqual(n.previous_marker(log), (A, D(2026, 12, 6)))
        for bad in ("", f"{n.SENT}not-a-hash 2026-12-06", f"{n.SENT}{A}", f"{n.SENT}{A} 2026-13-40", f"watch-fingerprint: {A}"):
            self.assertIsNone(n.previous_marker(bad), bad)

    def test_a_fingerprint_alone_is_not_a_marker(self):
        # A run whose DM failed prints its fingerprint and no marker, so the next run sends.
        self.assertIsNone(n.previous_marker(f"2026 {A}\n2026 watch-notify: send. x\n"))


class Decide(unittest.TestCase):
    def test_table(self):
        today = D(2026, 12, 8)
        self.assertEqual(n.decide(A, None, today)[0], n.SEND)
        self.assertEqual(n.decide(A, (B, today), today)[0], n.SEND)
        self.assertEqual(n.decide(A, (A, today), today)[0::2], (n.QUIET, today))
        self.assertEqual(n.decide(A, (A, D(2026, 12, 2)), today)[0::2], (n.QUIET, D(2026, 12, 2)))
        self.assertEqual(n.decide(A, (A, D(2026, 12, 1)), today)[0], n.SEND)
        self.assertEqual(n.decide(A, (A, D(2026, 12, 9)), today)[0], n.SEND)


class FetchPrevious(unittest.TestCase):
    ENV = {"GITHUB_REPOSITORY": "o/r", "GITHUB_TOKEN": "t", "WATCH_WORKFLOW": "w.yml", "GITHUB_RUN_ID": "9"}

    def fake(self, runs, log):
        seen = []

        def get(path, token, raw=False):
            seen.append(path)
            if "/workflows/" in path:
                return {"workflow_runs": runs}
            if path.endswith("/jobs?per_page=10"):
                return {"jobs": [{"id": 5}]}
            return log
        return get, seen

    def test_reads_the_newest_other_run(self):
        get, seen = self.fake([{"id": 9}, {"id": 8}, {"id": 7}], f"x {n.SENT}{A} 2026-12-06\n")
        mark, read = n.fetch_previous(self.ENV, get)
        self.assertEqual(mark, (A, D(2026, 12, 6)))
        self.assertIn("/runs/8/jobs", seen[1])
        self.assertIn("branch=main&status=completed", seen[0])
        self.assertIn("read run 8", read)

    def test_no_run_no_marker_and_a_failed_read_all_send(self):
        for get in (self.fake([{"id": 9}], "")[0], self.fake([{"id": 8}], "no marker here\n")[0]):
            mark, read = n.fetch_previous(self.ENV, get)
            self.assertIsNone(mark)
            self.assertEqual(n.decide(A, mark, D(2026, 12, 8))[0], n.SEND)

        def boom(*a, **k):
            raise OSError("down")
        self.assertEqual(n.fetch_previous(self.ENV, boom), (None, "could not read the previous run (OSError)"))
        self.assertIn("could not read", n.fetch_previous({})[1])


if __name__ == "__main__":
    unittest.main()
