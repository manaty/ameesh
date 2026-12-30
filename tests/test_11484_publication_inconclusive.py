# SPDX-License-Identifier: AGPL-3.0-only
"""#11484 : une lecture GitHub ratée n'est pas un contenu privé.

Le 30/12, la PR de #11478 (texte sans contenu privé) a été refusée deux fois
par la garde #9865 : l'index des titres privés n'avait pas été lu en entier.
Le refus disait « could not be checked in full » sans cause, sans relance, avec
le même code que pour un vrai contenu privé."""
import os
import stat
import subprocess
import sys
import tempfile
import unittest

from ameesh import github_identity, github_publication as gp

from tests.test_9865_publication_guard import (PRIVATE, PUBLIC, TITLE, _records,
                                               fake_read)

BODY = ("#11478 : gardes génériques des runners CI (umask entre modules, pip hors "
        "venv). Voir src/ameesh/train_contracts.py.")


def pr_create(body=BODY, repo=PUBLIC):
    return ["pr", "create", "--repo", repo, "--head", "lot/11478-ci-umask-pip-garde",
            "--title", "#11478 : gardes CI", "--body", body]


def flaky(failures):
    """La liste des titres de PRIVATE échoue `failures` fois (HTTP 502)."""
    base = fake_read({PUBLIC: "public", PRIVATE: "private"},
                     {PRIVATE: [(527, TITLE)]})
    calls = []

    def read(argv):
        if "--paginate" in argv:
            calls.append(argv)
            if len(calls) <= failures:
                return 1, "", "HTTP 502: Bad Gateway\nmore"
        return base(argv)
    return read, calls


class InconclusiveTest(unittest.TestCase):

    def test_private_target_citing_a_private_ticket_is_accepted(self):
        read, calls = flaky(99)
        self.assertIsNone(gp.refusal(pr_create("see %s#527: %s" % (PRIVATE, TITLE),
                                               repo=PRIVATE),
                                     env={}, read=read))
        self.assertEqual(calls, [])

    def test_public_target_citing_a_private_title_is_refused_and_named(self):
        read, _calls = flaky(0)
        env = {gp.ENV_PRIVATE: PRIVATE}
        message = gp.refusal(pr_create("follow-up of: %s" % TITLE), env=env, read=read)
        self.assertIn("%s#527 (title)" % PRIVATE, message)
        self.assertIn("publication refused", message)
        self.assertFalse(getattr(message, "inconclusive", False))

    def test_unavailable_github_is_inconclusive_after_one_retry(self):
        read, calls = flaky(99)
        env = {gp.ENV_PRIVATE: PRIVATE}
        message = gp.refusal(pr_create(), env=env, read=read)
        self.assertTrue(message.inconclusive)
        self.assertIn("publication inconclusive", message)
        # l'élément non lu et sa cause sont nommés, la relance est dite
        self.assertIn("titles of %s (gh exit 1: HTTP 502: Bad Gateway)" % PRIVATE, message)
        self.assertIn("after 1 retry", message)
        self.assertIn("exit %d" % gp.INCONCLUSIVE_EXIT, message)
        self.assertEqual(len(calls), 1 + gp.INCONCLUSIVE_RETRIES)

    def test_transient_failure_is_published_after_the_retry(self):
        read, calls = flaky(1)
        self.assertIsNone(gp.refusal(pr_create(), env={gp.ENV_PRIVATE: PRIVATE},
                                     read=read))
        self.assertEqual(len(calls), 2)
        # le contenu privé est toujours refusé après une relance réussie
        read, _calls = flaky(1)
        message = gp.refusal(pr_create(TITLE), env={gp.ENV_PRIVATE: PRIVATE}, read=read)
        self.assertIn("%s#527 (title)" % PRIVATE, message)
        self.assertFalse(getattr(message, "inconclusive", False))

    def test_a_given_index_is_not_retried(self):
        read, calls = flaky(99)
        idx = gp.Index(env={}, read=read, declared=[PRIVATE])
        message = gp.refusal(pr_create(), index=idx)
        self.assertTrue(message.inconclusive)
        self.assertEqual(len(calls), 1)

    def test_agent_shim_exits_75_when_github_does_not_answer(self):
        with tempfile.TemporaryDirectory() as d:
            record = os.path.join(d, "record.jsonl")
            real = os.path.join(d, "gh-real")
            with open(real, "w", encoding="utf-8") as fh:
                fh.write("#!%s\nimport json, sys\nargv = sys.argv[1:]\n"
                         "if argv[:1] == ['api'] and '--jq' in argv:\n"
                         "    print('private' if 'acme/' in argv[1] else 'public')\n"
                         "    sys.exit(0)\n"
                         "if argv[:1] == ['api']:\n"
                         "    sys.stderr.write('HTTP 502\\n'); sys.exit(1)\n"
                         "open(%r, 'a').write(json.dumps([argv, '']) + '\\n')\n"
                         % (sys.executable, record))
            os.chmod(real, os.stat(real).st_mode | stat.S_IXUSR)
            shim = github_identity.write_shim(os.path.join(d, "bin"))
            src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(
                __file__))), "src")
            env = dict(os.environ, PYTHONPATH=src, AMEESH_GH_REAL=real,
                       AMEESH_GITHUB_STATE=os.path.join(d, "state"),
                       AMEESH_PRIVATE_REPOS=PRIVATE)
            env.pop("AMEESH_TURN_ID", None)
            proc = subprocess.run([shim, *pr_create()], capture_output=True, text=True,
                                  env=env, timeout=120)
            self.assertEqual(proc.returncode, gp.INCONCLUSIVE_EXIT, proc.stderr)
            self.assertIn("publication inconclusive", proc.stderr)
            self.assertIn("titles of %s" % PRIVATE, proc.stderr)
            self.assertEqual(_records(record), [])


if __name__ == "__main__":
    unittest.main()
