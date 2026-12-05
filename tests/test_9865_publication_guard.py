# SPDX-License-Identifier: AGPL-3.0-only
"""#9865 : aucun titre ni référence d'un dépôt privé dans un ticket public.

Incident #9778 : des titres de tickets de dépôts privés publiés dans un
commentaire du ticket public manaty/ameesh#7034."""
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest

from ameesh import github_identity, github_publication as gp
from ameesh.modules.dev import plan_github

PUBLIC = "manaty/ameesh"
PRIVATE = "acme/secret-app"
TITLE = "Rotate the payment provider key in staging"


def fake_read(visibility, titles=None, calls=None):
    """Un `gh api` de lecture : visibilité par dépôt, titres récents."""
    titles = titles or {}

    def read(argv):
        if calls is not None:
            calls.append(list(argv))
        path = argv[1]
        match = re.fullmatch(r"repos/([^/]+/[^/?]+)", path)
        if match:
            value = visibility.get(match.group(1))
            return (0, value + "\n", "") if value else (1, "", "HTTP 404")
        match = re.match(r"repos/([^/]+/[^/]+)/issues\?.*page=(\d+)", path)
        if match:
            rows = titles.get(match.group(1), []) if match.group(2) == "1" else []
            return 0, "".join(json.dumps([n, t]) + "\n" for n, t in rows), ""
        match = re.match(r"search/issues\?q=user:([^&]+)&.*page=(\d+)", path)
        if match:
            rows = [("https://api.github.com/repos/" + repo, n, t)
                    for repo, items in titles.items() if repo.startswith(match.group(1) + "/")
                    for n, t in items] if match.group(2) == "1" else []
            return 0, "".join(json.dumps(list(r)) + "\n" for r in rows), ""
        return 1, "", "HTTP 404"
    return read


def index(visibility=None, titles=None, declared=(), calls=None):
    vis = {PUBLIC: "public", PRIVATE: "private"} if visibility is None else visibility
    return gp.Index(env={}, read=fake_read(vis, titles, calls), declared=declared)


def comment(body, repo=PUBLIC):
    return ["issue", "comment", "7034", "--repo", repo, "--body", body]


class RefusalTest(unittest.TestCase):

    def test_private_title_on_public_target_is_refused(self):
        idx = index(titles={PRIVATE: [(527, TITLE)]}, declared=[PRIVATE])
        message = gp.refusal(comment("Related work: %s." % TITLE.lower()), index=idx)
        self.assertIn("publication refused on manaty/ameesh", message)
        self.assertIn("acme/secret-app#527 (title)", message)
        self.assertNotIn(TITLE, message)        # la référence, jamais le titre
        self.assertIn("Nothing was published", message)

    def test_titles_of_a_whole_private_owner(self):
        calls = []
        idx = index(titles={PRIVATE: [(527, TITLE)]}, declared=["acme/*"], calls=calls)
        message = gp.refusal(comment("Todo: %s" % TITLE), index=idx)
        self.assertIn("acme/secret-app#527 (title)", message)
        # une requête de recherche, pas une lecture par dépôt
        self.assertEqual([c[1].split("?")[0] for c in calls if "--jq" in c],
                         ["search/issues", "repos/manaty/ameesh"])

    def test_unreadable_titles_are_reported_not_silent(self):
        idx = gp.Index(env={}, read=lambda argv: (1, "", "HTTP 502"), declared=[PRIVATE])
        self.assertEqual(idx.findings(TITLE, target=PUBLIC), [])
        self.assertEqual(idx.warnings, ["titles of acme/secret-app unreadable: not checked"])

    def test_private_target_is_allowed(self):
        idx = index(titles={PRIVATE: [(527, TITLE)]}, declared=[PRIVATE])
        other = "acme/other-private"
        idx2 = index({other: "private", PRIVATE: "private"},
                     titles={PRIVATE: [(527, TITLE)]}, declared=[PRIVATE])
        self.assertIsNone(gp.refusal(comment(TITLE, repo=PRIVATE), index=idx))
        self.assertIsNone(gp.refusal(comment("see %s#3 and %s" % (PRIVATE, TITLE),
                                             repo=other), index=idx2))

    def test_private_reference_is_refused(self):
        # déclaré au canon (owner/*), sans appel d'API pour la référence
        calls = []
        idx = index(declared=["acme/*"], calls=calls)
        message = gp.refusal(comment("Duplicate of acme/secret-app#12."), index=idx)
        self.assertIn("acme/secret-app#12", message)
        # connu par l'API seulement : référence de ticket et URL
        idx = index()
        self.assertIn("acme/secret-app#3", gp.refusal(comment("see acme/secret-app#3"),
                                                       index=idx))
        idx = index()
        message = gp.refusal(comment("https://github.com/acme/secret-app/issues/9"),
                             index=idx)
        self.assertIn("acme/secret-app#9", message)

    def test_text_without_private_elements_is_published(self):
        calls = []
        idx = index(titles={PRIVATE: [(527, TITLE)]}, declared=[PRIVATE], calls=calls)
        self.assertIsNone(gp.refusal(comment(
            "Merged by PR #12; see manaty/ameesh#7034 and src/ameesh/land.py."), index=idx))
        # un chemin n'est jamais lu comme un dépôt à interroger
        self.assertFalse(any(c[1] == "repos/src/ameesh" for c in calls))
        # un titre trop court n'est pas cherché
        idx = index(titles={PRIVATE: [(1, "Fix tests")]}, declared=[PRIVATE])
        self.assertIsNone(gp.refusal(comment("Fix tests"), index=idx))

    def test_unknown_target_is_public(self):
        idx = index({PRIVATE: "private"})          # cible illisible
        self.assertIsNotNone(gp.refusal(comment("see acme/secret-app#3",
                                                repo="manaty/unknown"), index=idx))

    def test_reads_and_other_gestures_are_not_checked(self):
        for argv in (["issue", "view", "7034", "--repo", PUBLIC],
                     ["api", "repos/%s/issues/1" % PUBLIC],
                     ["api", "-X", "POST", "repos/%s/actions/runs/1/cancel" % PUBLIC],
                     ["issue", "close", "7034", "--repo", PUBLIC]):
            self.assertIsNone(gp.publication(argv) and gp.publication(argv).texts or None)

    def test_api_input_and_fields(self):
        payload = json.dumps({"body": "see %s#4" % PRIVATE})
        pub = gp.publication(["api", "-X", "POST", "repos/%s/issues/7/comments" % PUBLIC,
                              "--input", "-"], lambda: payload)
        self.assertEqual(pub.repo, PUBLIC)
        self.assertTrue(pub.stdin_used)
        self.assertIn("acme/secret-app#4", gp.refusal(
            ["api", "repos/%s/issues/7/comments" % PUBLIC, "--input", "-"],
            lambda: payload, index=index()))
        self.assertIn("acme/secret-app#4", gp.refusal(
            ["api", "repos/%s/issues/7" % PUBLIC, "-X", "PATCH", "-f",
             "title=from acme/secret-app#4"], index=index()))
        pub = gp.publication(["pr", "create", "-R", "github.com/%s" % PUBLIC,
                              "-t", "T", "--body=B"])
        self.assertEqual((pub.repo, pub.texts), (PUBLIC, ["T", "B"]))

    def test_canon_card_lists_private_repositories(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "processus"))
            with open(os.path.join(root, gp.CANON_CARD), "w", encoding="utf-8") as fh:
                fh.write("---\ntype: Process\ntitle: \"x\"\nprivate_repos:\n"
                         "  - acme/*\n  - Other/Repo\n  - not a repo\n---\n\nbody\n")
            env = {"AMEESH_CANON": root, gp.ENV_PRIVATE: "x/y"}
            self.assertEqual(gp.declared_private(env), ("x/y", "acme/*", "other/repo"))


class GuardTest(unittest.TestCase):

    def test_guard_withholds_private_reference(self):
        idx = index(titles={PRIVATE: [(527, TITLE)]}, declared=[PRIVATE])
        guard = plan_github.make_guard(plan_github.Settings(), private=idx, target=PUBLIC)
        self.assertEqual(guard.problems("see acme/secret-app#2", public=True),
                         ["private repository reference"])
        self.assertEqual(guard.problems(TITLE, public=True),
                         ["private repository reference"])
        self.assertEqual(guard.problems("see %s#2" % PUBLIC, public=True), [])
        self.assertEqual(guard.problems("see acme/secret-app#2", public=False), [])


def _fake_gh(directory):
    """Un vrai `gh` factice : lectures d'API, écritures consignées."""
    record = os.path.join(directory, "record.jsonl")
    path = os.path.join(directory, "gh-real")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("#!%s\nimport json, sys\nargv = sys.argv[1:]\n"
                 "if argv[:1] == ['api'] and '--jq' in argv:\n"
                 "    print('private' if 'acme/' in argv[1] else 'public'); sys.exit(0)\n"
                 "data = sys.stdin.read() if not sys.stdin.isatty() else ''\n"
                 "open(%r, 'a').write(json.dumps([argv, data]) + '\\n')\n"
                 % (sys.executable, record))
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return path, record


def _records(record):
    if not os.path.exists(record):
        return []
    with open(record, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


class ChokePointTest(unittest.TestCase):

    def test_gh_run_refuses_without_calling_gh(self):
        with tempfile.TemporaryDirectory() as d:
            real, record = _fake_gh(d)
            gh = plan_github.Gh(gh=real, env={"PATH": os.environ.get("PATH", "")})
            code, _out, err = gh.run(["api", "-X", "POST",
                                      "repos/%s/issues/1/comments" % PUBLIC,
                                      "--input", "-"], json.dumps({"body": "acme/x#1"}))
            self.assertEqual(code, 1)
            self.assertIn("acme/x#1", err)
            self.assertEqual(_records(record), [])
            code, _out, _err = gh.run(["api", "-X", "POST",
                                       "repos/%s/issues/1/comments" % PUBLIC,
                                       "--input", "-"], json.dumps({"body": "ok #1"}))
            self.assertEqual(code, 0)
            self.assertEqual(len(_records(record)), 1)

    def test_agent_shim_refuses_and_hands_stdin_back(self):
        with tempfile.TemporaryDirectory() as d:
            real, record = _fake_gh(d)
            shim = github_identity.write_shim(os.path.join(d, "bin"))
            src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(
                __file__))), "src")
            env = dict(os.environ, PYTHONPATH=src, AMEESH_GH_REAL=real,
                       AMEESH_GITHUB_STATE=os.path.join(d, "state"))
            env.pop("AMEESH_TURN_ID", None)
            proc = subprocess.run([shim, "issue", "comment", "7034", "--repo", PUBLIC,
                                   "--body", "see acme/secret-app#527"],
                                  capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(proc.returncode, 1, proc.stderr)
            self.assertIn("acme/secret-app#527", proc.stderr)
            self.assertEqual(_records(record), [])
            body = json.dumps({"body": "all good"})
            proc = subprocess.run([shim, "api", "repos/%s/issues/1/comments" % PUBLIC,
                                   "--input", "-"], input=body,
                                  capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(_records(record)[-1][1], body)


if __name__ == "__main__":
    unittest.main()
