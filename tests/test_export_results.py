"""Offline export safety regression tests using only synthetic files."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools/export_results.py"
sys.path.insert(0, str(TOOL.parent))
spec = importlib.util.spec_from_file_location("mr_export", TOOL)
export = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export)


class ExportSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mr-export-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base / "output"
        self.source.mkdir()
        self.input = self.source / "result.csv"
        self.original = b"synthetic input marker\n"
        self.input.write_bytes(self.original)
        self.outside = self.base / "outside.txt"
        self.outside_original = b"synthetic outside marker\n"
        self.outside.write_bytes(self.outside_original)

    def run_export(self, out):
        p = subprocess.run([sys.executable, str(TOOL), str(self.source), "--out", str(out)],
                           capture_output=True, text=True, encoding="utf-8", timeout=30)
        return p.returncode, json.loads(p.stdout)

    def assert_sentinels(self):
        self.assertEqual(self.original, self.input.read_bytes())
        self.assertEqual(self.outside_original, self.outside.read_bytes())

    def test_existing_input_cannot_be_output(self):
        code, report = self.run_export(self.input)
        self.assertEqual(2, code)
        self.assertFalse(report["ok"])
        self.assert_sentinels()

    def test_source_symlink_cannot_export_outside_content(self):
        try:
            (self.source / "linked.csv").symlink_to(self.outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        out = self.base / "archive.zip"
        code, report = self.run_export(out)
        self.assertEqual(2, code)
        self.assertFalse(report["ok"])
        self.assertFalse(out.exists())
        self.assert_sentinels()

    def test_directory_symlink_is_not_silently_skipped(self):
        other = self.base / "other"
        other.mkdir()
        (other / "marker.txt").write_bytes(b"synthetic")
        try:
            (self.source / "linkdir").symlink_to(other, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("directory symlinks unavailable")
        out = self.base / "archive.zip"
        code, report = self.run_export(out)
        self.assertEqual(2, code)
        self.assertFalse(report["ok"])
        self.assertFalse(out.exists())
        self.assert_sentinels()

    def test_output_symlink_does_not_overwrite_target(self):
        out = self.base / "archive.zip"
        try:
            out.symlink_to(self.outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        code, report = self.run_export(out)
        self.assertEqual(2, code)
        self.assertFalse(report["ok"])
        self.assertTrue(out.is_symlink())
        self.assert_sentinels()

    def test_output_hardlink_does_not_overwrite_input(self):
        out = self.base / "archive.zip"
        try:
            os.link(self.input, out)
        except (OSError, NotImplementedError):
            self.skipTest("hardlinks unavailable")
        code, report = self.run_export(out)
        self.assertEqual(2, code)
        self.assertFalse(report["ok"])
        self.assertEqual(self.original, out.read_bytes())
        self.assert_sentinels()

    def test_nonzip_destination_preserved(self):
        code, report = self.run_export(self.outside)
        self.assertEqual(2, code)
        self.assertFalse(report["ok"])
        self.assert_sentinels()

    def test_new_zip_inside_source_excludes_itself_but_cannot_be_overwritten(self):
        out = self.source / "archive.zip"
        code, report = self.run_export(out)
        self.assertEqual(0, code)
        self.assertTrue(report["ok"])
        with zipfile.ZipFile(out) as zf:
            self.assertEqual(["output/result.csv"], zf.namelist())
            self.assertEqual(self.original, zf.read("output/result.csv"))
            self.assertIsNone(zf.testzip())
        before = out.read_bytes()
        code, report = self.run_export(out)
        self.assertEqual(2, code)
        self.assertFalse(report["ok"])
        self.assertEqual(before, out.read_bytes())
        self.assert_sentinels()

    def test_existing_zip_outside_source_replaced_only_after_success(self):
        out = self.base / "archive.zip"
        with zipfile.ZipFile(out, "w") as zf:
            zf.writestr("old.txt", b"old archive marker")
        code, report = self.run_export(out)
        self.assertEqual(0, code)
        self.assertTrue(report["ok"])
        with zipfile.ZipFile(out) as zf:
            self.assertEqual(["output/result.csv"], zf.namelist())
            self.assertEqual(self.original, zf.read("output/result.csv"))
            self.assertIsNone(zf.testzip())
        self.assert_sentinels()
        self.assertEqual([], list(self.base.glob(".mr-export-*.tmp")))

    def test_write_failure_preserves_existing_archive_and_inputs(self):
        out = self.base / "archive.zip"
        with zipfile.ZipFile(out, "w") as zf:
            zf.writestr("old.txt", b"old archive marker")
        before = out.read_bytes()
        another = self.source / "second.txt"
        another.write_bytes(b"fixture second")
        real_write = zipfile.ZipFile.write
        calls = 0
        def fail_second(zf, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("synthetic write failure")
            return real_write(zf, *args, **kwargs)
        stdout = io.StringIO()
        with patch.object(sys, "argv", [str(TOOL), str(self.source), "--out", str(out)]):
            with patch.object(zipfile.ZipFile, "write", new=fail_second):
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as cm:
                        export.main()
        self.assertEqual(1, cm.exception.code)
        self.assertFalse(json.loads(stdout.getvalue())["ok"])
        self.assertEqual(before, out.read_bytes())
        self.assertEqual(b"fixture second", another.read_bytes())
        self.assert_sentinels()
        self.assertEqual([], list(self.base.glob(".mr-export-*.tmp")))

    def test_source_hardlink_cannot_export_outside_alias(self):
        try:
            os.link(self.outside, self.source / "linked.csv")
        except (OSError, NotImplementedError):
            self.skipTest("hardlinks unavailable")
        out = self.base / "archive.zip"
        code, report = self.run_export(out)
        self.assertEqual(2, code)
        self.assertFalse(report["ok"])
        self.assertFalse(out.exists())
        self.assert_sentinels()

    def test_crc_failure_does_not_publish(self):
        out = self.base / "archive.zip"
        with zipfile.ZipFile(out, "w") as zf:
            zf.writestr("old.txt", b"old archive marker")
        before = out.read_bytes()
        stdout = io.StringIO()
        with patch.object(sys, "argv", [str(TOOL), str(self.source), "--out", str(out)]):
            with patch.object(zipfile.ZipFile, "testzip", return_value="output/result.csv"):
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as cm:
                        export.main()
        self.assertEqual(2, cm.exception.code)
        self.assertIn("ZIP", json.loads(stdout.getvalue())["error"])
        self.assertEqual(before, out.read_bytes())
        self.assert_sentinels()
        self.assertEqual([], list(self.base.glob(".mr-export-*.tmp")))

    def test_destination_appearing_during_stage_is_preserved(self):
        out = self.base / "archive.zip"
        real_write = zipfile.ZipFile.write
        new_bytes = b"independent fixture destination"
        def write_then_create(zf, *args, **kwargs):
            result = real_write(zf, *args, **kwargs)
            out.write_bytes(new_bytes)
            return result
        stdout = io.StringIO()
        with patch.object(sys, "argv", [str(TOOL), str(self.source), "--out", str(out)]):
            with patch.object(zipfile.ZipFile, "write", new=write_then_create):
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as cm:
                        export.main()
        self.assertEqual(2, cm.exception.code)
        self.assertFalse(json.loads(stdout.getvalue())["ok"])
        self.assertEqual(new_bytes, out.read_bytes())
        self.assert_sentinels()
        self.assertEqual([], list(self.base.glob(".mr-export-*.tmp")))

    @unittest.skipIf(os.sep == chr(92), "Windows filenames cannot contain backslashes")
    def test_ambiguous_archive_member_is_rejected(self):
        (self.source / (".." + chr(92) + "fixture.csv")).write_bytes(b"synthetic")
        out = self.base / "archive.zip"
        code, report = self.run_export(out)
        self.assertEqual(2, code)
        self.assertFalse(report["ok"])
        self.assertFalse(out.exists())
        self.assert_sentinels()


if __name__ == "__main__":
    unittest.main()
