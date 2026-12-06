#!/usr/bin/env python3
"""Tests for vault-config-watch-notify.py. Offline: no test calls GitHub."""
import datetime
import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("n", os.path.join(HERE, "vault-config-watch-notify.py"))
n = importlib.util.module_from_spec(spec)
spec.loader.exec_module(n)

TUE = datetime.datetime(2026, 12, 8, 11, 17, tzinfo=datetime.timezone.utc)
MON_FIRST = datetime.datetime(2026, 12, 7, 11, 17, tzinfo=datetime.timezone.utc)
MON_LATER = datetime.datetime(2026, 12, 7, 15, 17, tzinfo=datetime.timezone.utc)
LOG = """policies: 41 in Vault, 40 managed, 1 unmanaged, 0 missing
  UNMANAGED  some-name  is in Vault and main does not declare it
  note: drift vault_policy.x  changed in Vault outside Terraform since the last apply (not counted)
vault-config-watch: FINDINGS. examined 104 planned resources and 3 of 3 live listings (88 managed names): 1 finding(s), 0 unknown, 0 unread
"""


class Fingerprint(unittest.TestCase):
    def test_counts_and_notes_do_not_change_it(self):
        other = LOG.replace("104 planned", "109 planned").replace("41 in Vault, 40", "44 in Vault, 43")
        other = other.replace("  note: drift vault_policy.x", "  note: drift vault_policy.y")
        self.assertEqual(n.fingerprint(LOG), n.fingerprint(other))

    def test_each_change_to_a_finding_changes_it(self):
        base = n.fingerprint(LOG)
        self.assertNotEqual(base, n.fingerprint(LOG.replace("some-name", "other-name")))
        self.assertNotEqual(base, n.fingerprint(LOG + "  MISSING    a  is declared on main and Vault does not hold it\n"))
        self.assertNotEqual(base, n.fingerprint(LOG + "  CHANGED    vault_policy.a ['update']  x\n"))
        self.assertNotEqual(base, n.fingerprint(LOG.replace("FINDINGS", "NOT PROVED")))
        self.assertNotEqual(base, n.fingerprint(LOG + "jwt_roles: UNREAD. Vault refused or failed the listing.\n"))
        self.assertNotEqual(base, n.fingerprint(LOG.replace("  UNMANAGED  some-name  is in Vault and main does not declare it\n", "")))

    def test_empty_log_differs_from_ok_and_from_findings(self):
        ok = "vault-config-watch: ok. examined 104 planned resources\n"
        self.assertEqual(len({n.fingerprint(""), n.fingerprint(ok), n.fingerprint(LOG)}), 3)


class Previous(unittest.TestCase):
    def test_reads_the_printed_line_and_not_the_echoed_command(self):
        fp = n.fingerprint(LOG)
        log = (f'2026-12-06T14:23:29Z python3 scripts/vault-config-watch-notify.py fingerprint watch.log\n'
               f'2026-12-06T14:23:29Z echo "{n.MARK}$X"\n2026-12-06T14:23:30Z {n.MARK}{fp}\n')
        self.assertEqual(n.previous_fingerprint(log), fp)
        self.assertIsNone(n.previous_fingerprint(f'2026 {n.MARK}not-a-hash\n'))
        self.assertIsNone(n.previous_fingerprint(""))


class Decide(unittest.TestCase):
    def test_table(self):
        a, b = "a" * 64, "b" * 64
        self.assertEqual(n.decide(a, None, TUE)[0], n.SEND)
        self.assertEqual(n.decide(a, b, TUE)[0], n.SEND)
        self.assertEqual(n.decide(a, a, TUE)[0], n.QUIET)
        self.assertEqual(n.decide(a, a, MON_FIRST)[0], n.SEND)
        self.assertEqual(n.decide(a, a, MON_LATER)[0], n.QUIET)

    def test_a_failed_read_sends(self):
        fp, read = n.fetch_previous({})
        self.assertIsNone(fp)
        self.assertIn("could not read", read)
        self.assertEqual(n.decide("a" * 64, fp, TUE)[0], n.SEND)


if __name__ == "__main__":
    unittest.main()
