# SPDX-License-Identifier: AGPL-3.0-only
"""#11864 — un numéro sous la tête, lié par une somme signée, ne refuse plus le gel.

Constat claude2 (#278365) : `ameesh work milestone 11410 frozen` refusé
`migration-gap` (912 à ou sous develop à 912) alors que le train renumérote la
migration à la composition, sans en récrire les octets quand une somme signée
les lie (#11840) ; la renommer à la main ferait redemander la signature
(#276134).

Témoins : avec un train sur `nexlink:develop`, une migration « behind » dont
la déclaration lie la somme exacte à une décision passe le gel, tolérée et
notée ; la composition la renomme 912 → 913 sans changer ses octets. Cas
négatifs : sans somme signée, somme qui ne correspond plus, ou sans train, le
gel refuse comme avant.
"""
from __future__ import annotations

import hashlib
import json
import types
import unittest

from ameesh import staging_migrations, train_migrations

from tests import test_10891_gel_trou_train as gel_10891
from tests.test_10891_gel_trou_train import ITEM, MIG, _commit, _git, store

SQL = "-- 912 : schema_migrations.version en bigint\nselect 1;\n"
NAME = MIG + "/912_schema_migrations_version_bigint.sql"


def declaration(text: str, *, decision=276134) -> dict[str, str]:
    entry = {"checksum": hashlib.sha256(text.encode("utf-8")).hexdigest(),
             "decision": decision}
    return {staging_migrations.declaration_file(NAME): json.dumps(entry)}


class GelBehindSigneTest(gel_10891.GelTrouTrainTest):
    """develop à 912 (#11725 atterri) ; le lot ajoute encore 912."""

    def setUp(self) -> None:
        super().setUp()
        _git(self.repo, "switch", "-q", "develop")
        _commit(self.repo, {MIG + "/%d_other.sql" % n: "-- %d\n" % n
                            for n in range(850, 913)}, "cible : 912")
        _git(self.repo, "switch", "-q", "lot/10535")
        _git(self.repo, "merge", "-q", "develop")

    def test_a_signed_behind_migration_is_admitted_when_a_train_renumbers(self) -> None:
        sha = self.lot({NAME: SQL, **declaration(SQL)})
        tolerated: list[str] = []
        self.assertIsNone(self.gap(sha, store(), tolerated))
        self.assertEqual(len(tolerated), 1)
        self.assertIn("at or below develop (912)", tolerated[0])

    def test_the_freeze_passes_and_notes_the_tolerated_number(self) -> None:
        sha = self.lot({NAME: SQL, **declaration(SQL)})
        note, _warned, _run = self.before(sha, store())
        self.assertIn("912", note)

    def test_an_unsigned_behind_migration_is_still_refused(self) -> None:
        sha = self.lot({NAME: SQL})
        tolerated: list[str] = []
        self.assertIn("at or below develop (912)", self.gap(sha, store(), tolerated))
        self.assertEqual(tolerated, [])

    def test_a_declaration_without_decision_is_still_refused(self) -> None:
        sha = self.lot({NAME: SQL, **declaration(SQL, decision=None)})
        self.assertIn("at or below develop (912)", self.gap(sha, store(), []))

    def test_a_stale_signed_sum_is_still_refused(self) -> None:
        sha = self.lot({NAME: SQL + "-- changé\n", **declaration(SQL)})
        self.assertIn("at or below develop (912)", self.gap(sha, store(), []))

    def test_without_a_train_a_signed_behind_migration_is_still_refused(self) -> None:
        sha = self.lot({NAME: SQL, **declaration(SQL)})
        self.assertIn("at or below develop (912)", self.gap(sha, store(trains=()), []))

    def test_composition_renames_912_to_913_without_rewriting_bytes(self) -> None:
        sha = self.lot({NAME: SQL, **declaration(SQL)})
        layout = train_migrations.layout(types.SimpleNamespace(
            migrations=MIG, github="manaty/nexlink", repo=self.repo))
        row = dict(work_item_id=ITEM["id"], branch="lot/10535", generation=1,
                   target="develop", frozen_id=1, frozen_sha=sha,
                   source="github.com/manaty/nexlink")
        _git(self.repo, "switch", "-q", "develop")
        prefix = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "merge", "-q", "--no-ff", "-m", "Merge lot", "lot/10535")
        head = _git(self.repo, "rev-parse", "HEAD")
        out = train_migrations.rewrite(self.repo, prefix, head, layout, row)
        self.assertEqual([(m["reserved"], m["landed"]) for m in out["migrations"]],
                         [(912, 913)])
        landed = MIG + "/913_schema_migrations_version_bigint.sql"
        self.assertEqual(_git(self.repo, "show", "%s:%s" % (out["tree"], landed)),
                         SQL.rstrip("\n"))


# les témoins hérités de #10891 sont joués dans leur propre module
for _name in [n for n in vars(gel_10891.GelTrouTrainTest) if n.startswith("test_")]:
    setattr(GelBehindSigneTest, _name, None)


if __name__ == "__main__":
    unittest.main()
