# SPDX-License-Identifier: AGPL-3.0-only
"""#8511: detect unresolved names even in branches not exercised by tests."""
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from collections import Counter

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Existing findings, identified by file and name, not by line number. They are
# tracked for correction separately; no other undefined name is exempted.
EXISTING = Counter({
    ("src/ameesh/merge_queue.py", "Undefined name `plan_github`"),
    ("src/ameesh/review_designation_activation.py", "Undefined name `Iterable`"),
})


def check(*paths):
    result = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--isolated", "--no-cache",
         "--select", "F821", "--output-format", "json", *map(str, paths)],
        cwd=ROOT, text=True, capture_output=True,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError(f"ruff failed ({result.returncode}): {result.stderr}")
    return json.loads(result.stdout)


class UndefinedNamesTest(unittest.TestCase):
    def test_repository(self):
        findings = check(ROOT / "src", ROOT / "scripts")
        actual = Counter((pathlib.Path(f["filename"]).relative_to(ROOT).as_posix(),
                          f["message"]) for f in findings)
        self.assertFalse(actual - EXISTING, json.dumps(findings, indent=2))

    def test_unbound_name_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            witness = pathlib.Path(directory) / "witness.py"
            witness.write_text("def f():\n    return never_defined\n", encoding="utf-8")
            findings = check(witness)
        self.assertEqual([f["message"] for f in findings],
                         ["Undefined name `never_defined`"])


if __name__ == "__main__":
    unittest.main()
