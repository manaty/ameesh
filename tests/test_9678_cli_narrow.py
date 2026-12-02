# SPDX-License-Identifier: AGPL-3.0-only
"""#9678 (manaty/ameesh#6873) : CLI moins chère au démarrage.

* `build_parser(only=NAME)` ne construit que la sous-commande lue ; son
  parseur est identique à celui du parseur complet (aide de chaque niveau) ;
* `ameesh work links` passe par un parseur étroit, sans mesh_cli, et la
  même aide."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import time
import unittest

from ameesh import mesh_cli, storage, work
from ameesh import work_dependencies as dependencies
from tests.support import PgTestCase


def _helps(parser, path=()):
    """`{chemin: aide}` de `parser` et de tous ses sous-parseurs."""
    out = {path: parser.format_help()}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                out.update(_helps(child, path + (name,)))
    return out


def _subcommands(parser):
    return next(a for a in parser._actions
                if isinstance(a, argparse._SubParsersAction)).choices


class LazyParserTest(unittest.TestCase):
    def test_each_command_alone_matches_the_full_parser(self):
        full = mesh_cli.build_parser()
        names = _subcommands(full)
        self.assertIn("work", names)
        for name, child in names.items():
            with self.subTest(command=name):
                alone = _subcommands(mesh_cli.build_parser(only=name))
                self.assertEqual(list(alone), [name])
                self.assertEqual(_helps(alone[name]), _helps(child))

    def test_parse_is_unchanged_and_unknown_or_global_keeps_the_full_parser(self):
        argv = ["work", "links", "12", "--json"]
        self.assertEqual(vars(mesh_cli._parser_for("work").parse_args(argv)),
                         vars(mesh_cli.build_parser().parse_args(argv)))
        full = set(_subcommands(mesh_cli.build_parser()))
        for command in ("nope", "--help", "-h"):
            self.assertEqual(set(_subcommands(mesh_cli._parser_for(command))), full)

    def test_unknown_command_error_lists_every_choice(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            mesh_cli._parser_for("nope").parse_args(["nope"])
        self.assertIn("invalid choice", err.getvalue())
        # le libellé des choix varie selon le correctif de Python 3.12
        # (guillemets ou non) : seul le nom compte
        self.assertIn("work", err.getvalue().partition("choose from")[2])


class NarrowLinksParserTest(unittest.TestCase):
    def test_help_matches_the_full_parser(self):
        full = _subcommands(_subcommands(mesh_cli.build_parser())["work"])["links"]
        self.assertEqual(dependencies.links_parser().format_help(), full.format_help())

    def test_since_and_ids_bounds(self):
        now = 1_800_000_000.0
        self.assertEqual(dependencies.since_ts("2d", now), now - 2 * 86400)
        self.assertEqual(dependencies.since_ts("48h", now), now - 48 * 3600)
        self.assertEqual(dependencies.since_ts("2027-01-14T00:00:00Z", now),
                         dependencies.since_ts("2027-01-14", now))
        for bad in ("", "soon", "91d", "-1d", "2099-01-01"):
            with self.subTest(since=bad), self.assertRaises(work.WorkError):
                dependencies.since_ts(bad, now)
        self.assertEqual(dependencies.since_ts("120d", now, env={dependencies.LINKS_MAX_ENV: "200"}),
                         now - 120 * 86400)
        self.assertEqual(dependencies.parse_ids("3, 1,3 2"), [1, 2, 3])
        for bad in ("", "a,b", "0", ",".join(str(i) for i in range(1, 1002))):
            with self.subTest(ids=bad[:20]), self.assertRaises(work.WorkError):
                dependencies.parse_ids(bad)


class BulkLinksTest(PgTestCase):
    def setUp(self):
        self.db.execute("TRUNCATE work_items, work_creation_gate CASCADE")
        self.store = storage.of(self.db).work_dependencies

    def lots(self, out):
        return {row["id"]: [(r["label"], r["lot"]) for r in row["links"]] for row in out["lots"]}

    def test_open_set_is_the_open_plan_and_closed_lots_need_a_window(self):
        a, b, old, recent = [work.add(self.db, title=t, app="nexlink")["id"]
                             for t in ("a", "b", "old", "recent")]
        work.add(self.db, title="ailleurs", app="autre")
        self.store.add_link(a, b, "part_of", actor="test")
        self.store.add_link(recent, a, "duplicates", actor="test")
        self.store.add_link(old, b, "supersedes", actor="test")
        for lot in (old, recent):
            work.close(self.db, lot, abandoned=True)
        self.db.execute("UPDATE work_items SET updated_at = now() - interval '10 days'"
                        " WHERE id = %s", (old,))
        plan = [int(r["id"]) for r in storage.of(self.db).work.project_plan_rows("nexlink")]
        opened = dependencies.project_links(self.db, "nexlink")
        self.assertEqual([row["id"] for row in opened["lots"]], plan)
        self.assertEqual(sorted(plan), [a, b])
        self.assertNotIn("closed_since", opened)
        window = dependencies.project_links(self.db, "nexlink",
                                            closed_since_ts=time.time() - 3 * 86400)
        self.assertEqual(sorted(self.lots(window)), [a, b, recent])
        self.assertEqual(self.lots(window)[recent], [("duplicates", a)])
        self.assertEqual({row["id"]: row["state"] for row in window["lots"]}[recent], "closed")
        wide = dependencies.project_links(self.db, "nexlink",
                                          closed_since_ts=time.time() - 30 * 86400)
        self.assertEqual(self.lots(wide)[old], [("supersedes", b)])
        self.assertEqual(dependencies.project_links(self.db, "vide"),
                         {"project": "vide", "lots": []})

    def test_ids_read_any_state_and_name_missing_lots(self):
        a, b = [work.add(self.db, title=t)["id"] for t in "ab"]
        self.store.add_link(a, b, "duplicates", actor="test")
        work.close(self.db, a, abandoned=True)
        out = dependencies.ids_links(self.db, [a, b, 999999])
        self.assertEqual(self.lots(out), {a: [("duplicates", b)], b: [("duplicated by", a)]})
        self.assertEqual(out["missing"], [999999])

    def test_cli_bulk_reads_in_one_invocation(self):
        a, b = [work.add(self.db, title=t, app="nexlink")["id"] for t in "ab"]
        self.store.add_link(a, b, "part_of", actor="test")
        work.close(self.db, b, abandoned=True)
        proc = self.mesh("work", "links", "--project", "nexlink", "--since", "1d", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual([row["id"] for row in out["lots"]], [a, b])
        self.assertIn("closed_since", out)
        proc = self.mesh("work", "links", "--ids", "%d,%d" % (a, b))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("#%d part of #%d" % (a, b), proc.stdout)
        self.assertIn("#%d has part #%d" % (b, a), proc.stdout)
        proc = self.mesh("work", "links", "--project", "vide", "--since", "1d")
        self.assertEqual((proc.returncode, proc.stdout.strip()),
                         (0, "vide: no typed link on its open or recently closed lots"))
        for args, message in ((("--since", "1d"), "--since goes with --project"),
                              (("--project", "nexlink", "--ids", "1"), "not both"),
                              (("--ids", str(a), "--add", str(b), "--kind", "part_of"),
                               "no lot, no edit"),
                              (("--project", "nexlink", "--since", "400d"), "within 90 days")):
            with self.subTest(args=args):
                proc = self.mesh("work", "links", *args)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(message, proc.stderr)
        proc = self.mesh("work", "links", "--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("usage: agent-mesh work links", proc.stdout)


if __name__ == "__main__":
    unittest.main()
