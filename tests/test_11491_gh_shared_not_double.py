# SPDX-License-Identifier: AGPL-3.0-only
"""#11491 : un `gh` du client partagé n'est compté qu'une fois.

Le 30/12, `ameesh github usage` montrait 765 à 850 « gh directs »
`repos/manaty/ameesh/issues?` par heure : les pages de la projection, lues
par `GhApi` avec `SharedReads` et déjà comptées par `consumers` (94 % en 304),
recomptées par le hook des `gh` lancés hors shim (#11312) comme des requêtes
payantes. Le hook ne consigne plus que les `gh` hors client partagé."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest

from ameesh import github_usage

FAKE_GH = """#!/bin/sh
for a in "$@"; do
  case "$a" in "If-None-Match:"*) printf 'HTTP/2.0 304 Not Modified\\r\\nETag: "e1"\\r\\nX-RateLimit-Resource: core\\r\\nX-RateLimit-Remaining: 4000\\r\\n\\r\\n'; exit 1;; esac
done
printf 'HTTP/2.0 200 OK\\r\\nETag: "e1"\\r\\nX-RateLimit-Resource: core\\r\\nX-RateLimit-Remaining: 4000\\r\\n\\r\\n[]'
"""

SCRIPT = textwrap.dedent("""
    import subprocess, sys
    from ameesh.github_usage import install_spawn_journal
    from ameesh.modules.dev import plan_github
    install_spawn_journal()

    class Gh:
        def run(self, argv, stdin=None, timeout=None):
            p = subprocess.run(["gh", *argv], input=stdin, capture_output=True, text=True)
            return p.returncode, p.stdout, p.stderr

    reads = plan_github.SharedReads(sys.argv[1], caller="github-projection")
    shared = plan_github.GhApi(Gh(), reads=reads)
    path = "repos/o/r/issues?state=all&per_page=100&page=1"
    shared.get(path, ttl=0)          # 200, ETag gardé
    shared.get(path, ttl=0)          # 304
    plan_github._Writes(Gh(), reads=reads).write("PATCH", "repos/o/r/issues/1", {})
    plan_github.GhApi(Gh()).get("repos/o/r/pulls?per_page=1")   # sans cache : direct
""")


class SharedClientNotDoubleCountedTest(unittest.TestCase):

    def test_shared_gh_counted_by_consumers_only(self):
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "bin")
            os.makedirs(fake)
            gh = os.path.join(fake, "gh")
            with open(gh, "w") as fh:
                fh.write(FAKE_GH)
            os.chmod(gh, os.stat(gh).st_mode | stat.S_IEXEC)
            state = os.path.join(d, "state")
            env = dict(os.environ, AMEESH_GITHUB_STATE=state,
                       PATH=fake + os.pathsep + os.environ.get("PATH", ""))
            env.pop("AMEESH_GH_JOURNAL", None)
            env.pop(github_usage.SPAWN_JOURNAL_ENV, None)
            subprocess.run([sys.executable, "-c", SCRIPT, state], check=True, env=env)
            journal = os.path.join(state, "github")
            rows = []
            for name in sorted(os.listdir(journal)):
                if name.startswith("gestes-"):
                    with open(os.path.join(journal, name), encoding="utf-8") as fh:
                        rows += [json.loads(line) for line in fh]
            from ameesh.modules.dev import plan_github
            consumers = plan_github.SharedReads(state)._load().get("consumers") or {}
        # seul le `gh` hors client partagé est un « gh direct »
        self.assertEqual([r["argv"][1] for r in rows], ["repos/o/r/pulls?[valeur]"])
        records = [r for bucket in consumers.values() for r in bucket.values()]
        self.assertEqual(sum(r["requests"] for r in records), 3)
        self.assertEqual(sum(r["not_modified"] for r in records), 1)

    def test_nested_and_left_blocks(self):
        with tempfile.TemporaryDirectory() as d:
            argv = ["gh", "api", "repos/o/r/issues?page=1"]
            with github_usage.shared_client():
                with github_usage.shared_client():
                    self.assertFalse(github_usage.record_spawn(d, None, argv))
                self.assertFalse(github_usage.record_spawn(d, None, argv))
            self.assertTrue(github_usage.record_spawn(d, None, argv))


if __name__ == "__main__":
    unittest.main()
