"""Offline contract tests for the self-test report CLI itself."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("mr_selftest", ROOT / "scripts/selftest.py")
selftest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(selftest)


class SelftestReportTests(unittest.TestCase):
    def invoke(self, args, fail=False, abort=False):
        def fixture(_quick):
            selftest.doc_ok("fixture passed", True)
            selftest.skip("fixture skipped", "offline fixture")
            if fail:
                selftest.doc_ok("fixture failed", False, "synthetic failure")
            if abort:
                raise RuntimeError("synthetic harness exception")

        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            for group in ("group_b", "group_c", "group_d", "group_e", "group_fg",
                          "group_h", "group_i", "group_j", "group_k", "group_l",
                          "doc_case_count"):
                stack.enter_context(patch.object(selftest, group, lambda *args: None))
            stack.enter_context(patch.object(selftest, "group_a", fixture))
            stack.enter_context(contextlib.redirect_stdout(stdout))
            stack.enter_context(contextlib.redirect_stderr(stderr))
            code = selftest.main(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_machine_stdout_is_one_document_and_skip_is_not_pass(self):
        code, stdout, stderr = self.invoke(["--quick", "--json"])
        report = json.loads(stdout)
        self.assertEqual(0, code)
        self.assertEqual((2, 1, 1, 0, 1), tuple(
            report[k] for k in ("total", "passed", "skipped", "failed", "executed")))
        self.assertTrue(report["ok"])
        self.assertFalse(report["aborted"])
        self.assertEqual(["passed", "skipped"], [r["status"] for r in report["cases"]])
        self.assertTrue(report["cases"][1]["ok"])  # legacy compatibility
        self.assertIn("[PASS]", stderr)
        self.assertIn("[SKIP]", stderr)
        self.assertNotIn("[PASS]", stdout)

    def test_machine_failure_remains_nonzero_and_parseable(self):
        code, stdout, stderr = self.invoke(["--quick", "--json"], fail=True)
        report = json.loads(stdout)
        self.assertEqual(1, code)
        self.assertFalse(report["ok"])
        self.assertEqual(1, report["failed"])
        self.assertEqual(1, report["passed"])
        self.assertEqual(1, report["skipped"])
        self.assertEqual("failed", report["cases"][-1]["status"])
        self.assertIn("synthetic failure", stderr)

    def test_harness_abort_is_structured_failure(self):
        code, stdout, stderr = self.invoke(["--quick", "--json"], abort=True)
        report = json.loads(stdout)
        self.assertEqual(1, code)
        self.assertTrue(report["aborted"])
        self.assertFalse(report["ok"])
        self.assertEqual(1, report["failed"])
        self.assertEqual("harness", report["cases"][-1]["group"])
        self.assertIn("synthetic harness exception", stderr)

    def test_temp_directory_failure_is_structured(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(selftest.tempfile, "mkdtemp",
                          side_effect=PermissionError("fixture temp denied")):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = selftest.main(["--quick", "--json"])
        report = json.loads(stdout.getvalue())
        self.assertEqual(1, code)
        self.assertTrue(report["aborted"])
        self.assertEqual(1, report["failed"])
        self.assertIn("fixture temp denied", stderr.getvalue())

    def test_human_mode_keeps_progress_and_no_stale_counts(self):
        self.invoke(["--quick", "--json"], fail=True)
        code, stdout, stderr = self.invoke(["--quick"])
        self.assertEqual(0, code)
        self.assertIn("[PASS]", stdout)
        self.assertIn("[SKIP]", stdout)
        self.assertIn("总计 2 用例，失败 0，通过 1，跳过 1", stdout)
        self.assertNotIn("synthetic failure", stdout)


if __name__ == "__main__":
    unittest.main()
