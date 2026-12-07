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


def watch_output(policies=("p1",), jwt=("r1",), ssh=("s1",), live=None, changes=(), pad=0, drift=()):
    """Run the real watch check and return what it prints."""
    rs = [res("vault_policy", "name", p, f"vault_policy.{p}") for p in policies]
    rs += [res("vault_policy", "name", f"pad{i}", f"vault_policy.pad{i}") for i in range(pad)]
    rs += [res("vault_jwt_auth_backend_role", "role_name", r, f"vault_jwt_auth_backend_role.{r}", "jwt-github") for r in jwt]
    rs += [res("vault_ssh_secret_backend_role", "name", r, f"vault_ssh_secret_backend_role.{r}", "ssh-client-signer") for r in ssh]
    rcs = [{"address": r["address"], "change": {"actions": ["no-op"]}} for r in rs]
    rcs += [{"address": a, "change": {"actions": ["update"]}} for a in changes]
    plan = {"planned_values": {"root_module": {"resources": rs}}, "resource_changes": rcs,
            "resource_drift": [{"address": a, "change": {"actions": ["update"], "before": {"policy": "one"},
                                                         "after": {"policy": "two"}}} for a in drift]}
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
            "changed, then edited by hand": watch_output(changes=("vault_policy.p1",), drift=("vault_policy.p1",)),
            "changed, another edited by hand": watch_output(changes=("vault_policy.p1",), drift=("vault_policy.q",)),
            "no managed names": watch_output(policies=(), jwt=(), ssh=(), changes=("vault_policy.q",)),
            "no planned resources": "vault-config-watch: NOT PROVED. examined 0 planned resources and 3 of 3 live listings (0 managed names): 0 finding(s), 0 unknown, 0 unread\n",
            "unread policies": watch_output(live={"policies": None}),
            "unread jwt": watch_output(live={"jwt_roles": None}),
            "nothing printed": "",
            "input OSError": "vault-config-watch: could not read the input (OSError); nothing was examined.\n",
            "input ValueError": "vault-config-watch: could not read the input (ValueError); nothing was examined.\n",
            "init abort": "ABORT: terraform init failed.\n",
            "plan abort": "ABORT: terraform plan failed.\n",
            "plan abort, other cause": "Error: Unsupported argument\nABORT: terraform plan failed.\n",
            "static refusal": "guard: static check refused the directory\n",
            "fetch unread policies": "fetch: read 2 of 3 listings: policies=unread, jwt_roles=34, ssh_roles=14\n",
            "fetch unread jwt": "fetch: read 2 of 3 listings: policies=41, jwt_roles=unread, ssh_roles=14\n",
        }
        prints = {k: n.fingerprint(v) for k, v in outs.items()}
        self.assertEqual(len(set(prints.values())), len(prints), prints)

    def test_an_early_stop_ignores_counts_only(self):
        a = "fetch: read 2 of 3 listings: policies=unread, jwt_roles=34, ssh_roles=14\n"
        self.assertEqual(n.fingerprint(a), n.fingerprint(a.replace("34", "35")))

    def test_an_early_stop_ignores_ids_and_refresh_lines(self):
        a = "Error: denied (request id 3f2a9c1e-77aa-4b1c-9d2e-0a1b2c3d4e5f, RequestID 17A3F9C2B1D4E5F6)\nABORT: terraform plan failed.\n"
        b = "vault_policy.x: Refreshing state... [id=x]\nError: denied (request id 9e8d7c6b-11bb-4c2d-8e3f-ffeeddccbbaa, RequestID 18B4A0D3C2E5F607)\nABORT: terraform plan failed.\n"
        self.assertEqual(n.fingerprint(a), n.fingerprint(b))
        self.assertNotEqual(n.fingerprint(a), n.fingerprint(a.replace("denied", "timeout")))

    HEAD = "policies: 2 in Vault, 1 managed, 1 unmanaged, 0 missing\n"
    LINE = "  UNMANAGED  %s  is in Vault and main does not declare it\n"
    TAIL = "vault-config-watch: FINDINGS. examined 4 planned resources and 3 of 3 live listings (4 managed names): %d finding(s), 0 unknown, 0 unread\n"

    def never_repeats(self, log):
        self.assertNotEqual(n.fingerprint(log), n.fingerprint(log), log)

    def test_the_watch_prints_an_odd_name_as_one_line(self):
        for name in ("\nx", "x\ny", "x\rjwt_roles: 5 in Vault", "x y"):
            a = watch_output(live={"policies": ["p1", name]})
            self.assertEqual(n.fingerprint(a), n.fingerprint(a), repr(name))
            self.assertNotEqual(n.fingerprint(a), n.fingerprint(watch_output(live={"policies": ["p1", name + "z"]})))
        forged = watch_output(live={"policies": ["p1", "a  is in Vault and main does not declare it\njwt_roles: 5 in Vault", "z"]})
        honest = watch_output(live={"policies": ["p1", "a"], "jwt_roles": ["r1", "z"]})
        self.assertNotEqual(n.fingerprint(forged), n.fingerprint(honest))

    def test_a_result_the_parse_cannot_trust_never_repeats(self):
        ok = self.HEAD + self.LINE % "x" + self.TAIL % 1
        self.assertEqual(n.fingerprint(ok), n.fingerprint(ok))
        self.never_repeats(self.HEAD + self.LINE % "x" + self.TAIL % 2)                      # count says 2, 1 line
        self.never_repeats(self.HEAD + "  UNMANAGED  \n" + self.TAIL % 1)                    # a broken line
        self.never_repeats(self.HEAD + "  UNMANAGED  x\n" + self.LINE % "y" + self.TAIL % 1)  # a broken line, count fits
        self.never_repeats(self.HEAD + self.LINE % "a" + self.HEAD + self.LINE % "z" + self.TAIL % 2)  # a kind twice

    def test_equal_lines_count_twice_and_a_separator_does_not_split(self):
        tail = "vault-config-watch: FINDINGS. short\n"
        one, two = self.HEAD + self.LINE % "x" + tail, self.HEAD + self.LINE % "x" * 2 + tail
        self.assertNotEqual(n.fingerprint(one), n.fingerprint(two))
        for sep in ("\r", "\x0c", "\x85", " "):
            a, b = (self.HEAD + self.LINE % f"x{sep}{c}" + self.TAIL % 1 for c in "AB")
            self.assertEqual(n.fingerprint(a), n.fingerprint(a), repr(sep))
            self.assertNotEqual(n.fingerprint(a), n.fingerprint(b), repr(sep))

    def test_main_reads_the_file_without_newline_translation(self):
        with tempfile.TemporaryDirectory() as d:
            got = []
            for c in "AB":
                path = os.path.join(d, c)
                with open(path, "w", newline="") as fh:
                    fh.write(self.HEAD + self.LINE % f"x\r{c}" + self.TAIL % 1)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    self.assertEqual(n.main(["x", "fingerprint", path]), 0)
                    self.assertEqual(n.main(["x", "fingerprint", path]), 0)
                first, second = buf.getvalue().split()
                self.assertEqual(first, second)
                got.append(first)
            self.assertNotEqual(got[0], got[1])


class Marker(unittest.TestCase):
    def test_reads_the_last_printed_marker_and_not_the_echoed_command(self):
        T = "2026-12-06T14:23:29.1957140Z "
        log = (f"{T}python3 scripts/vault-config-watch-notify.py sent watch.log\n"
               f"{T}echo \"{n.SENT}$FP $DAY\"\n"
               f"{T}{n.QUIET_MARK}{B} 2026-12-01\n"
               f"{T}{n.SENT}{A} 2026-12-06\r\n")
        self.assertEqual(n.previous_marker(log), (A, D(2026, 12, 6)))
        for bad in ("", f"{T}{n.SENT}not-a-hash 2026-12-06", f"{T}{n.SENT}{A}", f"{T}{n.SENT}{A} 2026-13-40",
                    f"{T}{n.SENT}{A} 2026-12-06 and more",                        # text after the date
                    f"{n.SENT}{A} 2026-12-06",                                    # no timestamp: not a log line
                    f"{T}  UNMANAGED  {n.SENT}{A} 2026-12-06",                    # a name inside a finding line
                    f"{T}  UNMANAGED  x\u2028{T}{n.SENT}{A} 2026-12-06",          # a separator inside a name
                    f"{T}  UNMANAGED  x\r{T}{n.SENT}{A} 2026-12-06",
                    f"{T}\x1b[36;1m{n.SENT}{A} 2026-12-06\x1b[0m"):              # the echoed, coloured command
            self.assertIsNone(n.previous_marker(bad), repr(bad))

    def test_a_fingerprint_alone_is_not_a_marker(self):
        # A run whose DM failed prints its fingerprint and no marker, so the next run sends.
        self.assertIsNone(n.previous_marker(f"2026-12-06T14:23:29Z {A}\n2026-12-06T14:23:29Z watch-notify: send. x\n"))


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

    @staticmethod
    def mk(i, **over):
        r = {"id": i, "event": "schedule", "head_branch": "main", "path": ".github/workflows/w.yml",
             "head_repository": {"full_name": "o/r"}, "repository": {"full_name": "o/r"}}
        r.update(over)
        return r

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
        get, seen = self.fake([self.mk(9), self.mk(8, event="workflow_dispatch"), self.mk(7)], f"2026-12-06T14:23:29Z {n.SENT}{A} 2026-12-06\n")
        mark, read = n.fetch_previous(self.ENV, get)
        self.assertEqual(mark, (A, D(2026, 12, 6)))
        self.assertIn("/runs/8/jobs", seen[1])
        self.assertIn("branch=main&status=completed", seen[0])
        self.assertIn("read run 8", read)

    def test_no_run_no_marker_and_a_failed_read_all_send(self):
        for get in (self.fake([self.mk(9)], "")[0], self.fake([self.mk(8)], "no marker here\n")[0]):
            mark, read = n.fetch_previous(self.ENV, get)
            self.assertIsNone(mark)
            self.assertEqual(n.decide(A, mark, D(2026, 12, 8))[0], n.SEND)

        def boom(*a, **k):
            raise OSError("down")
        self.assertEqual(n.fetch_previous(self.ENV, boom), (None, "could not read the previous run (OSError)"))
        self.assertIn("could not read", n.fetch_previous({})[1])


    def test_a_run_this_repository_did_not_start_is_never_read(self):
        good = f"2026-12-06T14:23:29Z {n.SENT}{A} 2026-12-06\n"
        for over in ({"head_repository": {"full_name": "fork/r"}}, {"head_repository": None},
                     {"event": "pull_request"}, {"event": "pull_request_target"}, {"event": "push"},
                     {"head_branch": "other"}, {"path": ".github/workflows/x.yml"},
                     {"repository": {"full_name": "fork/r"}}):
            get, seen = self.fake([self.mk(9), self.mk(8, **over), self.mk(7)], good)
            mark, read = n.fetch_previous(self.ENV, get)
            self.assertIsNone(mark, over)
            self.assertEqual(len(seen), 1, "no job or log of that run was read")
            self.assertIn("not this repository's own run", read)


class Get(unittest.TestCase):
    """_get against two local servers: the token goes to the first host only."""

    def serve(self, handler):
        import http.server
        import threading
        srv = http.server.HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv

    def test_ok_and_redirect(self):
        import http.server
        seen = {}

        class Target(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen["target"] = self.headers.get("Authorization")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"the log")

            def log_message(self, *a):
                pass
        target = self.serve(Target)

        class Api(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen["api"] = self.headers.get("Authorization")
                if self.path == "/json":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"a": 1}')
                    return
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target.server_port}/x")
                self.end_headers()

            def log_message(self, *a):
                pass
        api = self.serve(Api)
        old, n.API = n.API, f"http://127.0.0.1:{api.server_port}"
        self.addCleanup(setattr, n, "API", old)
        self.assertEqual(n._get("/json", "SECRET"), {"a": 1})
        self.assertEqual(seen["api"], "Bearer SECRET")
        with self.assertRaises(Exception):          # a redirect to a non-https URL is refused
            n._get("/plain", "SECRET", True)
        self.assertNotIn("target", seen)
        old_ok, n.REDIRECT_OK = n.REDIRECT_OK, ("http://127.0.0.1:",)
        self.addCleanup(setattr, n, "REDIRECT_OK", old_ok)
        self.assertEqual(n._get("/plain", "SECRET", True), "the log")
        self.assertIsNone(seen["target"])


if __name__ == "__main__":
    unittest.main()
