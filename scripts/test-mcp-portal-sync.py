#!/usr/bin/env python3
"""Tests for mcp-portal-sync.py against a fake Cloudflare API. No network, no Vault."""
import contextlib
import importlib.util
import io
import json
from datetime import datetime, timezone
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ACCOUNT = "a" * 32
TOKEN = "t" * 40
SEEN = []


def result(status="ready", auth="connected", tools=("get_overview", "get_glance"), error=None, synced="now"):
    if synced == "now":
        synced = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"success": True, "result": {"id": "x", "status": status, "authentication_status": auth, "error": error,
                                        "tools": [{"name": n, "secret_field": "never printed"} for n in tools],
                                        "last_successful_sync": synced}}


ANSWERS = {}
OLD = "2026-12-16T07:00:00Z"


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def handle_any(self):
        SEEN.append((self.command, self.path, self.headers.get("Authorization")))
        server = self.path.split("/servers/")[1].split("/")[0]
        code, body = ANSWERS.get(server, (200, result()))
        if isinstance(body, list):  # a queue: one answer per call, the last one repeats
            body = body.pop(0) if len(body) > 1 else body[0]
        data = json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

    do_GET = handle_any
    do_POST = handle_any


class SyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        os.environ["MCP_SYNC_POLLS"], os.environ["MCP_SYNC_POLL_GAP"] = "2", "0"
        os.environ["MCP_SYNC_CF_API"] = f"http://127.0.0.1:{cls.srv.server_port}/client/v4"
        spec = importlib.util.spec_from_file_location("sync", Path(__file__).with_name("mcp-portal-sync.py"))
        cls.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.m)
        cls.m.vault_secret = lambda: (TOKEN, ACCOUNT)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); cls.srv.server_close()

    def setUp(self):
        SEEN.clear(); ANSWERS.clear()

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = self.m.main(list(argv))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_sync_posts_once_per_server_and_says_what_it_asked(self):
        code, out, _ = self.run_main("--expect", "lab:get_glance")
        self.assertEqual(code, 0)
        self.assertEqual([(m, p) for m, p, _ in SEEN],
                         [("POST", f"/client/v4/accounts/{ACCOUNT}/access/ai-controls/mcp/servers/{s}/sync") for s in ("lab", "plane", "media")])
        self.assertTrue(all(a == f"Bearer {TOKEN}" for _, _, a in SEEN))
        self.assertIn("sync: asked 3 server(s); ready 3, failed 0", out)
        self.assertIn("lab: expected tool get_glance is present.", out)
        # Nothing secret or unasked reaches the public log.
        for hidden in (TOKEN, ACCOUNT, "never printed"):
            self.assertNotIn(hidden, out)

    def test_check_mode_reads_and_changes_nothing(self):
        code, out, _ = self.run_main("--mode", "check", "--servers", "lab")
        self.assertEqual((code, [(m, p.endswith("/servers/lab")) for m, p, _ in SEEN]), (0, [("GET", True)]))
        self.assertIn("check: asked 1 server(s); ready 1, failed 0", out)

    def test_a_missing_expected_tool_fails(self):
        ANSWERS["lab"] = (200, result(tools=("get_overview",)))
        code, out, _ = self.run_main("--servers", "lab", "--expect", "lab:get_glance")
        self.assertEqual(code, 1)
        self.assertIn("expected tool get_glance is ABSENT", out)

    def test_each_bad_state_fails_and_the_other_servers_are_still_asked(self):
        ANSWERS["lab"] = (200, result(status="error", error="upstream ::error::said\nno"))
        ANSWERS["plane"] = (200, result(auth="stale"))
        ANSWERS["media"] = (200, result(tools=()))
        code, out, _ = self.run_main()
        self.assertEqual(code, 1)
        self.assertEqual(len(SEEN), 3)
        self.assertIn("lab: NOT READY", out)
        self.assertNotIn("::error::", out)  # a Cloudflare string cannot write a workflow command
        self.assertIn("plane: an administrator must sign the server in again", out)
        self.assertIn("media: the tool list is empty or unreadable", out)
        self.assertIn("sync: asked 3 server(s); ready 0, failed 3", out)

    def test_http_failure_and_a_body_without_success_fail(self):
        ANSWERS["lab"] = (403, {"success": False, "errors": [{"message": "secret detail"}]})
        ANSWERS["plane"] = (200, {"success": False})
        code, out, _ = self.run_main("--servers", "lab,plane")
        self.assertEqual(code, 1)
        self.assertIn("lab: the sync call failed: Cloudflare answered HTTP 403. The token needs Account > MCP Portals > Edit.", out)
        self.assertIn("plane: the sync call failed: Cloudflare answered without success", out)
        self.assertNotIn("secret detail", out)

    def test_a_sync_must_show_it_happened(self):
        # ready with the old tools proves nothing: the time must be this run's and no error may stay.
        ANSWERS["lab"] = (200, result(synced=OLD))
        ANSWERS["plane"] = (200, result(error="upstream refused"))
        ANSWERS["media"] = (200, result(synced=None))
        code, out, _ = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("lab: last_successful_sync is missing or older than this run, so the sync is NOT PROVED.", out)
        self.assertIn("lab: read the server 2 more time(s) after the sync call.", out)
        self.assertIn("plane: the sync left an error: upstream refused", out)
        self.assertIn("media: last_successful_sync is missing or older", out)
        self.assertIn("ready 0, failed 3", out)
        # check mode reads the stored state, so an old time is not a failure there.
        SEEN.clear()
        code, out, _ = self.run_main("--mode", "check", "--servers", "lab")
        self.assertEqual((code, len(SEEN)), (0, 1))

    def test_a_slow_sync_passes_once_a_later_read_is_fresh(self):
        ANSWERS["lab"] = (200, [result(synced=OLD), result()])
        code, out, _ = self.run_main("--servers", "lab")
        self.assertEqual(code, 0)
        self.assertEqual([m for m, _, _ in SEEN], ["POST", "GET"])
        self.assertIn("lab: read the server 1 more time(s) after the sync call.", out)

    def test_an_unknown_sign_in_state_and_unreadable_tools_do_not_pass(self):
        ANSWERS["lab"] = (200, result(auth=None))
        ANSWERS["plane"] = (200, result(auth="manual"))
        body = result(); body["result"]["tools"] = "nope"
        ANSWERS["media"] = (200, body)
        code, out, _ = self.run_main()
        self.assertEqual(code, 1)
        # The real API sends no authentication_status, so an absent one is not a failure.
        self.assertNotIn("lab: sign-in state", out)
        self.assertIn("plane: sign-in state manual is not one", out)
        self.assertIn("media: the tool list is empty or unreadable", out)
        body = result(); body["result"]["tools"].append({"name": "bad name"})
        ANSWERS.clear(); ANSWERS["lab"] = (200, body)
        code, out, _ = self.run_main("--servers", "lab")
        self.assertEqual(code, 0)
        self.assertIn("tools=2 unreadable_entries=1", out)

    def test_a_redirect_is_refused(self):
        class R(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                self.send_response(302); self.send_header("Location", os.environ["MCP_SYNC_CF_API"] + "/x/servers/lab"); self.end_headers()
        srv = HTTPServer(("127.0.0.1", 0), R)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        old = self.m.CF_API
        self.m.CF_API = f"http://127.0.0.1:{srv.server_port}"
        try:
            code, out, _ = self.run_main("--servers", "lab")
        finally:
            self.m.CF_API = old; srv.shutdown(); srv.server_close()
        self.assertEqual((code, SEEN), (1, []))
        self.assertIn("lab: the sync call failed: Cloudflare answered HTTP 302.", out)

    def test_a_refused_sync_prints_the_stored_reason_and_fails(self):
        ANSWERS["media"] = (200, [{"success": False}, result(status="error", error="Authorization failed: needs_reauth", synced=OLD)])
        code, out, _ = self.run_main("--servers", "media")
        self.assertEqual(code, 1)
        self.assertEqual([m for m, _, _ in SEEN], ["POST", "GET"])
        self.assertIn("media: the sync call failed: Cloudflare answered without success and a result object.", out)
        self.assertIn("media: the server's stored state follows.", out)
        self.assertIn("needs_reauth", out)
        self.assertIn("sync: asked 1 server(s); ready 0, failed 1", out)

    def test_bad_arguments_ask_nothing(self):
        for argv in (("--servers", "lab,evil"), ("--servers", "lab,lab"), ("--expect", "lab:bad name"), ("--servers", "lab", "--expect", "plane:x")):
            code, _, err = self.run_main(*argv)
            self.assertEqual(code, 2, argv)
            self.assertIn("FAILED", err)
        self.assertEqual(SEEN, [])


if __name__ == "__main__":
    unittest.main()
