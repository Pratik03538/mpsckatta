import tempfile
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from build_student_ready_db import EXPECTED, build, find_source

class StudentReadyDatabaseTests(unittest.TestCase):
    def test_build_exact_student_ready_subset(self):
        source = find_source(None)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "student_ready.db"
            report = build(source, output)
            self.assertEqual(report["status"], "PASS")
            self.assertEqual(report["counts"]["questions"], EXPECTED)
            self.assertEqual(report["counts"]["options"], EXPECTED * 4)
            self.assertEqual(report["counts"]["answers"], EXPECTED)
            self.assertEqual(report["counts"]["review_view"], 0)
            self.assertEqual(report["counts"]["answer_option_mismatches"], 0)

    def test_does_not_overwrite_without_explicit_flag(self):
        source = find_source(None)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "keep.db"
            output.write_bytes(b"do-not-overwrite")
            with self.assertRaises(Exception):
                build(source, output, overwrite=False)
            self.assertEqual(output.read_bytes(), b"do-not-overwrite")

if __name__ == "__main__": unittest.main(verbosity=2)
