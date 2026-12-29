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


def fake_read(visibility, titles=None, calls=None, orgs=None):
    """Un `gh api` de lecture : visibilité par dépôt, tous les titres d'un
    dépôt (`--paginate`), dépôts d'une organisation."""
    titles = titles or {}

    def read(argv):
        if calls is not None:
            calls.append(list(argv))
        args = [a for a in argv if a != "--paginate"]
        path = args[1]
        match = re.fullmatch(r"repos/([^/]+/[^/?]+)", path)
        if match:
            value = visibility.get(match.group(1))
            return (0, value + "\n", "") if value else (1, "", "HTTP 404")
        if "--paginate" not in argv:
            return 1, "", "a list is always read in full"
        match = re.match(r"repos/([^/]+/[^/]+)/issues\?", path)
        if match:
            rows = titles.get(match.group(1), [])
            return 0, "".join(json.dumps([n, t]) + "\n" for n, t in rows), ""
        match = re.match(r"orgs/([^/]+)/repos\?", path)
        if match:
            names = (orgs or {}).get(match.group(1))
            if names is None:
                names = sorted(r for r in titles if r.startswith(match.group(1) + "/"))
            return 0, "".join(json.dumps(r) + "\n" for r in names), ""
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
        other = "acme/other-app"
        idx = index(titles={PRIVATE: [(527, TITLE)], other: [(4, "Billing export")]},
                    declared=["acme/*"], calls=calls)
        message = gp.refusal(comment("Todo: %s, then billing export" % TITLE), index=idx)
        self.assertIn("acme/secret-app#527 (title)", message)
        self.assertIn("acme/other-app#4 (title)", message)
        # tous les dépôts de l'organisation, chacun lu en entier
        self.assertEqual(sorted(c[2].split("?")[0] for c in calls if "--paginate" in c),
                         ["orgs/acme/repos", "repos/acme/other-app/issues",
                          "repos/acme/secret-app/issues"])

    def test_old_tickets_beyond_the_recent_ones_are_indexed(self):
        # 450 tickets : le plus ancien est cherché comme les autres
        rows = [(n, "Ticket number %d of the private backlog" % n) for n in range(1, 451)]
        idx = index(titles={PRIVATE: rows}, declared=[PRIVATE])
        message = gp.refusal(comment("ticket number 1 of the private backlog"), index=idx)
        self.assertIn("acme/secret-app#1 (title)", message)

    def test_short_titles_are_checked(self):
        idx = index(titles={PRIVATE: [(5, "Key leak"), (6, "Login")]}, declared=[PRIVATE])
        self.assertIn("acme/secret-app#5 (title)",
                      gp.refusal(comment("about the key leak"), index=idx))
        # un titre d'un seul mot aussi, en mot entier
        for title in ("env_mycontoso", "OpenAI"):
            idx = index(titles={PRIVATE: [(527, title)]}, declared=[PRIVATE])
            self.assertIn("acme/secret-app#527 (title)",
                          gp.refusal(comment("see %s." % title.lower()), index=idx))
        idx = index(titles={PRIVATE: [(527, "OpenAI")]}, declared=[PRIVATE])
        self.assertIsNone(gp.refusal(comment("openaiish wording"), index=idx))

    def test_unreadable_titles_refuse_a_public_target(self):
        both = ([PRIVATE], ["acme/*"])
        for read, declareds in (
                (lambda argv: (1, "", "HTTP 502"), both),
                # sortie tronquée : une ligne illisible
                (lambda argv: (0, '[1, "Some title here"]\n[2, "cut', ""), both),
                # organisation sans aucun dépôt lisible
                (fake_read({PUBLIC: "public"}, {PRIVATE: [(1, "a b")]}, orgs={"acme": []}),
                 (["acme/*"],))):
            for declared in declareds:
                idx = gp.Index(env={}, read=read, declared=declared)
                message = gp.refusal(comment("nothing private here"), index=idx)
                self.assertIsNotNone(message, declared)
                self.assertIn("could not be checked in full", message)
                self.assertIn("Nothing was published", message)
                self.assertTrue(idx.warnings)
        # cible privée : le doute ne retient rien
        idx = gp.Index(env={}, read=lambda argv: (0, "private\n", "") if "--paginate"
                       not in argv else (1, "", "HTTP 502"), declared=[PRIVATE])
        self.assertIsNone(gp.refusal(comment("x", repo="acme/other"), index=idx))
        # aucun dépôt privé connu : rien à lire, rien à refuser
        idx = gp.Index(env={}, read=lambda argv: (1, "", "HTTP 502"), declared=[])
        self.assertIsNone(gp.refusal(comment("plain text"), index=idx))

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

    def test_scp_urls_of_a_private_repository_are_refused(self):
        for text in ("git@github.com:acme/secret-app.git", "github.com:acme/secret-app",
                     "clone git@github.com:acme/secret-app"):
            message = gp.refusal(comment(text), index=index(declared=["acme/*"]))
            self.assertIn("acme/secret-app", message, text)
            # connu par l'API seulement : l'URL scp est lue comme une URL
            message = gp.refusal(comment(text), index=index())
            self.assertIn("acme/secret-app", message, text)
        # cible privée : admise
        self.assertIsNone(gp.refusal(comment("git@github.com:acme/secret-app.git",
                                             repo=PRIVATE), index=index(declared=["acme/*"])))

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


class FalsePositiveTest(unittest.TestCase):
    """#10971 (manaty/ameesh#8059) : cible privée d'organisation lue « inconnue »,
    titres privés d'un seul mot courant."""

    def test_common_one_word_title_counts_only_by_its_reference(self):
        for title in ("Login", "refactoring", "TODO", "Login?", "Refactoring.", "TODO:"):
            word = re.sub(r"\W", "", title).lower()
            # ni seul, ni avec le nom de son dépôt (acme/app, « Login »)
            for text in ("the %s step is done" % word, "the %s page of the secret app" % word):
                idx = index(titles={PRIVATE: [(6, title)]}, declared=[PRIVATE])
                self.assertIsNone(gp.refusal(comment(text), index=idx), (title, text))
            # sa référence repo#N reste refusée
            idx = index(titles={PRIVATE: [(6, title)]}, declared=[PRIVATE])
            self.assertIn("acme/secret-app#6", gp.refusal(
                comment("%s, see acme/secret-app#6" % word), index=idx), title)
        # identifiants et phrases de plusieurs mots : toujours stricts
        for title in ("env_mycontoso", "OpenAI", "v2", "Key leak", "env_x:", "v2?"):
            idx = index(titles={PRIVATE: [(5, title)]}, declared=[PRIVATE])
            self.assertIn("acme/secret-app#5 (title)",
                          gp.refusal(comment("see %s." % title.lower()), index=idx), title)

    def test_private_target_is_read_first_and_out_of_budget(self):
        calls = []
        other = "acme/other-private"
        idx = index({PUBLIC: "public", other: "private"},
                    titles={PRIVATE: [(527, TITLE)]}, declared=[PRIVATE], calls=calls)
        idx._started -= gp.REFRESH_BUDGET_S + 1
        self.assertIsNone(gp.refusal(comment(TITLE, repo=other), index=idx))
        # l'index des titres n'est pas lu pour une cible privée
        self.assertFalse(any("--paginate" in c for c in calls))

    def test_cached_unknown_target_is_read_again(self):
        other = "acme/other-private"
        idx = index({PUBLIC: "public", other: "private"},
                    titles={PRIVATE: [(527, TITLE)]}, declared=[PRIVATE])
        idx._load()["visibility"][other] = ["unknown", idx.now + gp.VISIBILITY_RETRY]
        self.assertIsNone(gp.refusal(comment(TITLE, repo=other), index=idx))
        self.assertEqual(idx._load()["visibility"][other][0], "private")

    def test_failed_target_read_is_retried_once(self):
        other = "acme/other-private"
        base, failed = fake_read({other: "private"}), []

        def read(argv):
            if argv[1] == "repos/" + other and not failed:
                failed.append(argv)
                return 1, "", "HTTP 502"
            return base(argv)
        idx = gp.Index(env={}, read=read, declared=[PRIVATE])
        self.assertIsNone(gp.refusal(comment(TITLE, repo=other), index=idx))
        self.assertEqual(len(failed), 1)
        # une référence citée n'est lue qu'une fois : la borne reste
        calls = []
        idx = gp.Index(env={}, read=fake_read({PUBLIC: "public"}, calls=calls), declared=[])
        gp.refusal(comment("see acme/secret-app#3"), index=idx)
        self.assertEqual([c[1] for c in calls].count("repos/acme/secret-app"), 1)


class EdgeCaseTest(unittest.TestCase):
    """#9878 : cas limites relevés à la relecture de #9865."""

    def test_references_beyond_max_lookups_are_a_doubt(self):
        repos = ["vendor%d/lib" % i for i in range(gp.MAX_LOOKUPS + 1)]
        vis = dict({PUBLIC: "public"}, **{r: "public" for r in repos})
        text = " ".join("%s#1" % r for r in repos)
        idx = index(vis)
        message = gp.refusal(comment(text), index=idx)
        self.assertIn("could not be checked in full", message)
        self.assertIn("visibility of %s" % repos[-1], message)
        # cible privée : la borne ne retient rien, la cible est lue hors borne
        vis["acme/other"] = "private"
        self.assertIsNone(gp.refusal(comment(text, repo="acme/other"), index=index(vis)))
        # sous la borne : publié
        self.assertIsNone(gp.refusal(comment(" ".join("%s#1" % r for r in repos[:-1])),
                                     index=index(vis)))

    def test_spent_refresh_budget_is_a_doubt_and_not_cached(self):
        idx = index()
        idx._started -= gp.REFRESH_BUDGET_S + 1
        message = gp.refusal(comment("see acme/secret-app#3"), index=idx)
        self.assertIn("visibility of acme/secret-app (refresh budget spent)", message)
        self.assertNotIn(PRIVATE, idx._load()["visibility"])

    def test_api_urls_are_references(self):
        for url in ("https://api.github.com/repos/acme/secret-app/issues/9",
                    "api.github.com/repos/acme/secret-app"):
            self.assertIn("acme/secret-app", gp.refusal(comment(url), index=index()), url)
            self.assertIn("acme/secret-app", gp.refusal(
                comment(url), index=index(declared=["acme/*"])), url)
        self.assertIn("acme/secret-app#9", gp.refusal(comment(
            "https://api.github.com/repos/acme/secret-app/issues/9"), index=index()))
        self.assertIsNone(gp.refusal(comment(
            "https://api.github.com/repos/manaty/ameesh/issues/9"), index=index()))

    def test_owner_fallback_lists_only_the_authenticated_account(self):
        def read_as(login):
            def read(argv):
                path = [a for a in argv if a != "--paginate"][1]
                if path.startswith("orgs/"):
                    return 1, "", "HTTP 404"
                if path == "user":
                    return 0, login + "\n", ""
                if path.startswith("user/repos"):
                    return 0, json.dumps("acme/shared") + "\n", ""
                if path.startswith("repos/acme/shared/issues"):
                    return 0, json.dumps([1, "Shared roadmap"]) + "\n", ""
                return 1, "", "HTTP 404"
            return read
        # un autre compte : `user/repos` ne rend que les dépôts partagés, doute
        idx = gp.Index(env={}, read=read_as("someone"), declared=["acme/*"])
        message = gp.refusal(comment("nothing private here"), index=idx)
        self.assertIn("titles of acme/*", message)
        # le compte authentifié lui-même : sa liste est complète
        idx = gp.Index(env={}, read=read_as("acme"), declared=["acme/*"])
        self.assertIsNone(gp.refusal(comment("nothing private here"), index=idx))
        self.assertIn("acme/shared#1 (title)", gp.refusal(comment("the shared roadmap"),
                                                          index=idx))

    def test_unreadable_canon_card_is_a_doubt(self):
        with tempfile.TemporaryDirectory() as root:
            env = {"AMEESH_CANON": root}
            # carte absente
            self.assertEqual(gp.declared_private(env), ())
            idx = gp.Index(env=env, read=fake_read({PUBLIC: "public"}))
            message = gp.refusal(comment("plain text"), index=idx)
            self.assertIn("canon card", message)
            # carte illisible, puis clé qui n'est pas une liste
            os.makedirs(os.path.join(root, "processus"))
            for front in ("private_repos: [unclosed\n", "private_repos: acme/*\n"):
                with open(os.path.join(root, gp.CANON_CARD), "w", encoding="utf-8") as fh:
                    fh.write("---\ntype: Process\n%s---\n\nbody\n" % front)
                idx = gp.Index(env=env, read=fake_read({PUBLIC: "public"}))
                self.assertIn("canon card", gp.refusal(comment("plain text"), index=idx),
                              front)
            # carte lisible sans la clé : aucun doute
            with open(os.path.join(root, gp.CANON_CARD), "w", encoding="utf-8") as fh:
                fh.write("---\ntype: Process\n---\n\nbody\n")
            idx = gp.Index(env=env, read=fake_read({PUBLIC: "public"}))
            self.assertIsNone(gp.refusal(comment("plain text"), index=idx))

    def test_fill_and_editor_are_refused_on_a_public_target(self):
        for argv in (["pr", "create", "--repo", PUBLIC, "--fill"],
                     ["pr", "create", "--repo", PUBLIC, "-f", "--base", "main"],
                     ["pr", "create", "--repo", PUBLIC, "--fill-verbose", "-t", "T"],
                     ["pr", "comment", "1", "--repo", PUBLIC, "--editor"],
                     ["issue", "create", "--repo", PUBLIC, "-e"],
                     ["issue", "comment", "1", "--repo", PUBLIC, "--editor"]):
            message = gp.refusal(argv, index=index())
            self.assertIn("cannot read", message, argv)
            self.assertIn("Nothing was published", message, argv)
            # cible privée : admise
            private = [PRIVATE if a == PUBLIC else a for a in argv]
            self.assertIsNone(gp.refusal(private, index=index()), argv)
        # titre et corps explicites : `--fill` n'ajoute rien
        self.assertIsNone(gp.refusal(["pr", "create", "--repo", PUBLIC, "--fill",
                                      "-t", "T", "-b", "B"], index=index()))


class FederatedCanonCardTest(unittest.TestCase):
    """#10797 : la carte `demandes-github.md` se lit dans le périmètre ameesh
    déclaré par le `federation.yaml` du canon fédéré."""

    @staticmethod
    def write(root, rel, text):
        path = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    @staticmethod
    def card(*entries):
        return ("---\ntype: Process\ntitle: \"Demandes\"\nprivate_repos:\n"
                + "".join("  - %s\n" % entry for entry in entries)
                + "---\n\nbody\n")

    @staticmethod
    def manifest(scope=None):
        text = ("federation: \"0.1\"\nid: acme\nroot: home\nmembers:\n"
                "  - id: home\n    ref: main\n    bundle: .\n"
                "    entrypoint: index.md\n    workspace_path: home\n"
                "    enforcement: required\n"
                "extensions:\n  ameesh:\n")
        if scope is None:
            return text + "    projects: {}\n"
        return text + "    scope: %s\n" % scope

    def test_federated_canon_reads_the_card_in_its_scope(self):
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "federation.yaml", self.manifest("[ameesh]"))
            self.write(root, "ameesh/processus/demandes-github.md",
                       self.card(PRIVATE, "Other/Repo"))
            env = {"AMEESH_CANON": root, gp.ENV_PRIVATE: "x/y"}
            self.assertEqual(gp._declared(env),
                             (("x/y", PRIVATE, "other/repo"), []))
            env = {"AMEESH_CANON": root}
            idx = gp.Index(env=env, read=fake_read({PUBLIC: "public"}))
            self.assertEqual(idx.incomplete, [])
            message = gp.refusal(comment("see %s#3" % PRIVATE), index=idx)
            self.assertIn("%s#3" % PRIVATE, message)
            self.assertNotIn("canon card", message)
            self.assertIsNone(gp.refusal(comment("plain public text"), index=idx))

    def test_legacy_scope_form_is_read_too(self):
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "federation.yaml",
                       "federation: \"0.1\"\nroot: home\nmembers: []\n"
                       "ameesh:\n  scope: ameesh\n")
            self.write(root, "ameesh/processus/demandes-github.md", self.card(PRIVATE))
            self.assertEqual(gp._declared({"AMEESH_CANON": root}),
                             ((PRIVATE,), []))

    def test_canon_without_scope_still_reads_the_root_card(self):
        for manifest in (None, self.manifest(), self.manifest(".")):
            with self.subTest(manifest=manifest):
                with tempfile.TemporaryDirectory() as root:
                    if manifest is not None:
                        self.write(root, "federation.yaml", manifest)
                    self.write(root, "processus/demandes-github.md", self.card(PRIVATE))
                    self.assertEqual(gp._declared({"AMEESH_CANON": root}),
                                     ((PRIVATE,), []))

    def test_missing_card_in_both_locations_is_a_doubt(self):
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "federation.yaml", self.manifest("[ameesh]"))
            env = {"AMEESH_CANON": root, gp.ENV_PRIVATE: "x/y"}
            entries, doubts = gp._declared(env)
            self.assertEqual(entries, ("x/y",))
            self.assertEqual(len(doubts), 1)
            self.assertIn("canon card", doubts[0])
            self.assertIn(os.path.join("ameesh", "processus", "demandes-github.md"),
                          doubts[0])
            idx = gp.Index(env={"AMEESH_CANON": root},
                           read=fake_read({PUBLIC: "public"}))
            self.assertIn("canon card",
                          gp.refusal(comment("plain text"), index=idx))

    def test_card_outside_the_declared_scope_is_never_read(self):
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "federation.yaml", self.manifest("[ameesh]"))
            self.write(root, "processus/demandes-github.md", self.card("acme/root-card"))
            self.write(root, "other/processus/demandes-github.md",
                       self.card("acme/other-card"))
            self.write(root, "ameesh/processus/demandes-github.md", self.card("acme/scoped"))
            self.assertEqual(gp._declared({"AMEESH_CANON": root}),
                             (("acme/scoped",), []))
            os.remove(os.path.join(root, "ameesh", "processus", "demandes-github.md"))
            entries, doubts = gp._declared({"AMEESH_CANON": root})
            self.assertEqual(entries, ())
            self.assertEqual(len(doubts), 1)
            self.assertIn("canon card", doubts[0])
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "federation.yaml", self.manifest("[equipe-b]"))
            self.write(root, "ameesh/processus/demandes-github.md",
                       self.card("acme/wrong-scope"))
            entries, doubts = gp._declared({"AMEESH_CANON": root})
            self.assertEqual(entries, ())
            self.assertEqual(len(doubts), 1)
            self.assertIn("equipe-b", doubts[0])

    def test_scope_list_reads_any_declared_folder_without_a_false_doubt(self):
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "federation.yaml", self.manifest("[ameesh, equipe-b]"))
            self.write(root, "equipe-b/processus/demandes-github.md", self.card(PRIVATE))
            self.assertEqual(gp._declared({"AMEESH_CANON": root}),
                             ((PRIVATE,), []))
            self.write(root, "ameesh/processus/demandes-github.md",
                       self.card("acme/second"))
            self.assertEqual(gp._declared({"AMEESH_CANON": root}),
                             (("acme/second", PRIVATE), []))

    def test_invalid_federation_or_scope_is_a_doubt(self):
        cases = (
            "federation: [unclosed\n",
            "federation: \"0.1\"\nroot: home\nmembers: []\n"
            "extensions:\n  ameesh:\n    scope: ../outside\n",
            "federation: \"0.1\"\nroot: home\nmembers: []\n"
            "extensions:\n  ameesh: [scope]\n",
        )
        for manifest in cases:
            with self.subTest(manifest=manifest):
                with tempfile.TemporaryDirectory() as root:
                    self.write(root, "federation.yaml", manifest)
                    self.write(root, "processus/demandes-github.md", self.card(PRIVATE))
                    entries, doubts = gp._declared({"AMEESH_CANON": root})
                    self.assertEqual(entries, ())
                    self.assertTrue(doubts)

    def test_scoped_subtree_as_canon_root_is_unchanged(self):
        with tempfile.TemporaryDirectory() as repo:
            self.write(repo, "federation.yaml", self.manifest("[ameesh]"))
            self.write(repo, "ameesh/processus/demandes-github.md", self.card(PRIVATE))
            self.assertEqual(gp._declared({"AMEESH_CANON": os.path.join(repo, "ameesh")}),
                             ((PRIVATE,), []))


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
        idx = gp.Index(env={}, read=lambda argv: (1, "", "HTTP 502"), declared=[PRIVATE])
        guard = plan_github.make_guard(plan_github.Settings(), private=idx, target=PUBLIC)
        self.assertEqual(guard.problems("plain text", public=True),
                         ["private titles unverified"])
        # référence trouvée ET titres illisibles : les deux raisons
        self.assertEqual(guard.problems("see acme/secret-app#2", public=True),
                         ["private repository reference", "private titles unverified"])


def _fake_gh(directory):
    """Un vrai `gh` factice : lectures d'API, écritures consignées."""
    record = os.path.join(directory, "record.jsonl")
    path = os.path.join(directory, "gh-real")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("#!%s\nimport json, sys\nargv = sys.argv[1:]\n"
                 "if argv[:1] == ['api'] and '-i' in argv:\n"
                 "    print('HTTP/1.1 200 OK\\r\\n\\r\\n[]'); sys.exit(0)\n"
                 "if argv[:1] == ['api'] and '--paginate' in argv:\n"
                 "    sys.exit(0)\n"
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

    def test_agent_shim_without_the_guard_refuses_writes(self):
        with tempfile.TemporaryDirectory() as d:
            real, record = _fake_gh(d)
            shim = github_identity.write_shim(os.path.join(d, "bin"))
            # ni l'interpréteur ni le dépôt de l'auteur du gh ne voient la
            # garde : la racine embarquée pointe nulle part
            root = os.path.dirname(os.path.dirname(os.path.abspath(github_identity.__file__)))
            with open(shim, encoding="utf-8") as fh:
                text = fh.read()
            self.assertIn(repr(root), text)
            with open(shim, "w", encoding="utf-8") as fh:
                fh.write(text.replace(repr(root), repr(os.path.join(d, "nowhere"))))
            # ameesh introuvable : un paquet `ameesh` vide masque le vrai
            fake = os.path.join(d, "py", "ameesh")
            os.makedirs(fake)
            open(os.path.join(fake, "__init__.py"), "w").close()
            env = dict(os.environ, PYTHONPATH=os.path.dirname(fake), AMEESH_GH_REAL=real,
                       AMEESH_GITHUB_STATE=os.path.join(d, "state"))
            env.pop("AMEESH_TURN_ID", None)
            for argv in (["issue", "comment", "1", "--repo", PUBLIC, "--body", "x"],
                         ["pr", "create", "--title", "t", "--body", "b"],
                         ["api", "repos/%s/issues/1/comments" % PUBLIC, "-f", "body=x"],
                         ["api", "-X", "PATCH", "repos/%s/issues/1" % PUBLIC],
                         ["api", "--method=POST", "repos/%s/issues" % PUBLIC]):
                proc = subprocess.run([shim, *argv], capture_output=True, text=True,
                                      env=env, timeout=60, stdin=subprocess.DEVNULL)
                self.assertEqual(proc.returncode, 1, argv)
                self.assertIn("publication guard unavailable", proc.stderr)
            self.assertEqual(_records(record), [])
            # une lecture part toujours
            proc = subprocess.run([shim, "issue", "view", "1", "--repo", PUBLIC],
                                  capture_output=True, text=True, env=env, timeout=60,
                                  stdin=subprocess.DEVNULL)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(len(_records(record)), 1)

    def test_agent_shim_prefers_its_writer_over_an_older_ameesh(self):
        """Venv partagé plus ancien que la garde : le gh prend l'ameesh qui
        l'a écrit, et la garde refuse au lieu de bloquer toute écriture."""
        with tempfile.TemporaryDirectory() as d:
            real, record = _fake_gh(d)
            shim = github_identity.write_shim(os.path.join(d, "bin"))
            old = os.path.join(d, "py", "ameesh")
            os.makedirs(old)
            open(os.path.join(old, "__init__.py"), "w").close()
            env = dict(os.environ, PYTHONPATH=os.path.dirname(old), AMEESH_GH_REAL=real,
                       AMEESH_GITHUB_STATE=os.path.join(d, "state"))
            env.pop("AMEESH_TURN_ID", None)
            proc = subprocess.run([shim, "issue", "comment", "1", "--repo", PUBLIC,
                                   "--body", "see acme/secret-app#5"], capture_output=True,
                                  text=True, env=env, timeout=60, stdin=subprocess.DEVNULL)
            self.assertEqual(proc.returncode, 1, proc.stderr)
            self.assertIn("acme/secret-app#5", proc.stderr)
            proc = subprocess.run([shim, "issue", "comment", "1", "--repo", PUBLIC,
                                   "--body", "all good"], capture_output=True, text=True,
                                  env=env, timeout=60, stdin=subprocess.DEVNULL)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(len(_records(record)), 1)

    def test_agent_shim_ignores_an_intermediate_ameesh_that_has_the_module(self):
        """#9880 : un ameesh intermédiaire porte déjà `github_publication`
        (version antérieure, garde plus faible). L'import réussit, donc le
        repli sur ImportError ne s'applique pas : le gh doit charger la racine
        de son auteur sans condition, jamais ce paquet-là."""
        with tempfile.TemporaryDirectory() as d:
            real, record = _fake_gh(d)
            shim = github_identity.write_shim(os.path.join(d, "bin"))
            old = os.path.join(d, "py", "ameesh")
            os.makedirs(old)
            open(os.path.join(old, "__init__.py"), "w", encoding="utf-8").close()
            with open(os.path.join(old, "github_publication.py"), "w",
                      encoding="utf-8") as fh:
                # garde d'une version intermédiaire : elle laisse tout passer
                fh.write("def refusal(argv, stdin=''):\n    return ''\n")
            env = dict(os.environ, PYTHONPATH=os.path.dirname(old), AMEESH_GH_REAL=real,
                       AMEESH_GITHUB_STATE=os.path.join(d, "state"))
            env.pop("AMEESH_TURN_ID", None)
            proc = subprocess.run([shim, "issue", "comment", "1", "--repo", PUBLIC,
                                   "--body", "see acme/secret-app#5"], capture_output=True,
                                  text=True, env=env, timeout=60, stdin=subprocess.DEVNULL)
            self.assertEqual(proc.returncode, 1, proc.stderr)
            self.assertIn("acme/secret-app#5", proc.stderr)
            self.assertEqual(_records(record), [])


if __name__ == "__main__":
    unittest.main()


from ameesh import work as _work  # noqa: E402
from unittest import mock  # noqa: E402

from .fake_github import FakeGh  # noqa: E402
from .support import PgTestCase  # noqa: E402


class _DoubtfulIndex(gp.Index):
    """Un index dont les titres privés sont illisibles (API en 502)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.incomplete = ["acme-private/*"]

    def findings(self, text, *, target=None):
        return []


class _DoubtfulIndexWithReference(_DoubtfulIndex):
    """Titres illisibles, et une référence privée trouvée dans chaque champ :
    aucun champ ne porte le doute seul, seule la double raison reporte."""

    def findings(self, text, *, target=None):
        return ["acme-private/app#3"] if (text or "").strip() else []


class MirrorDoubtTest(PgTestCase):
    """Revue dev3 sur d57da7a8 : un doute de lecture ne vide jamais le corps."""

    def test_unverified_private_titles_defer_the_lot_and_keep_the_body(self):
        repo = "acme/web"
        gh = FakeGh()
        gh.repo(repo)["visibility"] = "public"
        settings = plan_github.parse_settings({"projects": {"web": repo}, "host": "atelier"})
        lot = _work.add(self.db, title="Export CSV", app="web",
                        body="Résumé public : l'export perd des lignes")
        plan_github.project_lots(self.db, gh, "web", repo, settings=settings)
        before = gh.issue(repo, "Export CSV")
        self.assertIn("l'export perd des lignes", before["body"])
        self.db.execute("UPDATE work_items SET body = %s WHERE id = %s",
                        ("Résumé public : nouveau résumé", lot["id"]))
        gh.reset_calls()
        with mock.patch.object(gp, "Index", _DoubtfulIndex):
            report = plan_github.project_lots(self.db, gh, "web", repo, settings=settings)
        self.assertEqual(gh.writes(), [])
        self.assertEqual([(r["work_item"], r["action"]) for r in report["issues"]],
                         [(lot["id"], "deferred")])
        after = gh.issue(repo, "Export CSV")
        self.assertEqual((after["title"], after["body"]), (before["title"], before["body"]))
        # le doute levé, le passage suivant écrit le nouveau résumé
        plan_github.project_lots(self.db, gh, "web", repo, settings=settings)
        self.assertIn("nouveau résumé", gh.issue(repo, "Export CSV")["body"])

    def test_reference_and_unverified_titles_together_defer_the_lot(self):
        """Revue cx2 sur 035ab02f : une référence trouvée ne masque pas le doute."""
        repo = "acme/web"
        gh = FakeGh()
        gh.repo(repo)["visibility"] = "public"
        settings = plan_github.parse_settings({"projects": {"web": repo}, "host": "atelier"})
        lot = _work.add(self.db, title="Export CSV", app="web",
                        body="Résumé public : l'export perd des lignes")
        plan_github.project_lots(self.db, gh, "web", repo, settings=settings)
        before = gh.issue(repo, "Export CSV")
        self.db.execute("UPDATE work_items SET body = %s WHERE id = %s",
                        ("Résumé public : voir acme-private/app#3", lot["id"]))
        gh.reset_calls()
        with mock.patch.object(gp, "Index", _DoubtfulIndexWithReference):
            report = plan_github.project_lots(self.db, gh, "web", repo, settings=settings)
        self.assertEqual(gh.writes(), [])
        self.assertEqual([(r["work_item"], r["action"]) for r in report["issues"]],
                         [(lot["id"], "deferred")])
        after = gh.issue(repo, "Export CSV")
        self.assertEqual((after["title"], after["body"]), (before["title"], before["body"]))

    def test_deferred_lot_never_comments_nor_closes_its_duplicates(self):
        """#9880 : le report sur doute est strictement silencieux — la boucle
        des doublons ne commente ni ne ferme un second miroir du même lot."""
        repo = "acme/web"
        gh = FakeGh()
        gh.repo(repo)["visibility"] = "public"
        settings = plan_github.parse_settings({"projects": {"web": repo}, "host": "atelier"})
        lot = _work.add(self.db, title="Export CSV", app="web",
                        body="Résumé public : l'export perd des lignes")
        plan_github.project_lots(self.db, gh, "web", repo, settings=settings)
        kept = gh.issue(repo, "Export CSV")
        # un second miroir du même lot (marqueur identique) : la passe le
        # fermerait comme doublon, même quand le lot est reporté sur doute
        duplicate = dict(kept)
        duplicate.update({"id": 9999, "number": 999, "state": "open",
                          "body": "<!-- ameesh:work=%d -->\nancien miroir"
                                  % lot["id"]})
        gh.repo(repo)["issues"].append(duplicate)
        gh.repo(repo)["comments"].clear()
        self.db.execute("UPDATE work_items SET body = %s WHERE id = %s",
                        ("Résumé public : nouveau résumé", lot["id"]))
        gh.reset_calls()
        with mock.patch.object(gp, "Index", _DoubtfulIndex):
            report = plan_github.project_lots(self.db, gh, "web", repo, settings=settings)
        self.assertEqual([(r["work_item"], r["action"]) for r in report["issues"]],
                         [(lot["id"], "deferred")])
        self.assertEqual(gh.writes(), [])
        after = gh.repo(repo)["issues"][-1]
        self.assertEqual((after["state"], after.get("state_reason")), ("open", None))
        self.assertEqual(gh.repo(repo)["comments"], {})
