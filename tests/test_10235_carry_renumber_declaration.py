# SPDX-License-Identifier: AGPL-3.0-only
"""#10235 : la renumérotation admet la ligne de la déclaration de staging.

Constat de mty-amh-impl-06 (#250966, 10/12) sur #10068, migration 0653 → 0657 :
le report refusait la tête, « .ameesh/staging-migrations.json differs outside a
test or a conflict ». La déclaration porte l'empreinte du SQL, qui change avec
les jetons du numéro. Admis : la ligne de la migration renommée prend le nouveau
chemin pour clé, son `restore` renuméroté et l'empreinte du fichier renuméroté,
rien d'autre. Refus : empreinte fausse, autre champ ou autre ligne changés,
ancienne clé gardée, retouche cachée dans l'historique."""
from __future__ import annotations

import hashlib
import json
import os

from ameesh import verdict_carry

from .test_2442_verdict_carry import _git
from . import test_7000_verdict_carry_renumber as renumbering

_commit, _put = renumbering._commit, renumbering._put

POLICY = ".ameesh/staging-migrations.json"
OTHER = "supabase/migrations/753_admission.sql"


def _sha(root, path):
    with open(os.path.join(root, path), "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


class DeclarationTest(renumbering.RenumberingTest):
    """Le banc de #7000, la tête relue déclarant aussi 784 (et 753) en staging."""

    def setUp(self) -> None:
        super().setUp()
        self.write({
            self.MIG % "784": {"checksum": _sha(self.root, self.MIG % "784"), "lot": 6953,
                               "restore": self.ROLL % "784"},
            OTHER: {"checksum": _sha(self.root, OTHER), "lot": 753,
                    "restore": "supabase/rollback/753_restore.sql"},
        })
        _git(self.root, "commit", "-q", "--amend", "--no-edit")
        self.reviewed = _git(self.root, "rev-parse", "HEAD")

    def read(self):
        with open(os.path.join(self.root, POLICY), encoding="utf-8") as fh:
            return json.load(fh)["declarations"]

    def write(self, declarations):
        _put(self.root, POLICY, json.dumps(
            {"schema": "ameesh-staging-migrations/1", "declarations": declarations},
            indent=2) + "\n")

    def redeclare(self, new="783", *, edit=None):
        """La ligne de 784 renumérotée en `new` ; `edit` retouche les lignes."""
        declarations = self.read()
        entry = declarations.pop(self.MIG % "784")
        entry.update(checksum=_sha(self.root, self.MIG % new), restore=self.ROLL % new)
        declarations[self.MIG % new] = entry
        if edit:
            edit(declarations)
        self.write(declarations)
        return _commit(self.root, "redeclare")

    def test_the_case_of_10068_is_an_adaptation(self):
        self.rename()
        self.references()
        ok, why, adaptation = self.carriable(self.redeclare())
        self.assertTrue(ok and adaptation, why)
        self.assertIn("adaptation : renumérotation 784→783", why)
        self.assertIn("3 commit(s) proved", why)

    def test_in_one_commit(self):
        self.rename()
        self.references()
        self.redeclare()
        _git(self.root, "reset", "-q", "--soft", "HEAD~3")
        ok, why, adaptation = self.carriable(_commit(self.root, "renumber"))
        self.assertTrue(ok and adaptation, why)
        self.assertIn("1 commit(s) proved", why)

    def test_a_wrong_checksum_is_refused(self):
        self.rename()
        self.references()
        frozen = self.redeclare(edit=lambda d: d[self.MIG % "783"].update(checksum="0" * 64))
        self.refused(frozen, POLICY + " is changed beyond the renumbering")

    def test_the_checksum_before_the_references_is_refused(self):
        # l'empreinte du fichier renommé mais pas encore retouché n'est pas la sienne
        self.rename()
        self.redeclare()
        self.refused(self.references(), POLICY + " is changed beyond the renumbering")

    def test_another_field_changed_is_refused(self):
        self.rename()
        self.references()
        frozen = self.redeclare(edit=lambda d: d[self.MIG % "783"].update(lot=1))
        self.refused(frozen, POLICY + " is changed beyond the renumbering")

    def test_another_line_changed_is_refused(self):
        self.rename()
        self.references()
        frozen = self.redeclare(edit=lambda d: d[OTHER].update(restore="x_restore.sql"))
        self.refused(frozen, POLICY + " is changed beyond the renumbering")

    def test_a_restore_beyond_its_number_is_refused(self):
        self.rename()
        self.references()
        frozen = self.redeclare(edit=lambda d: d[self.MIG % "783"].update(
            restore="supabase/rollback/783_other_restore.sql"))
        self.refused(frozen, POLICY + " is changed beyond the renumbering")

    def test_the_old_key_kept_is_refused(self):
        self.rename()
        self.references()
        old = self.read()[self.MIG % "784"]
        frozen = self.redeclare(edit=lambda d: d.update({self.MIG % "784": old}))
        self.refused(frozen, POLICY + " is changed beyond the renumbering")

    def test_without_a_renumbering_the_declaration_is_refused(self):
        self.rename()
        self.references()
        self.refused(self.redeclare(), "differs outside a test or a conflict", renumber=None)

    def test_a_line_touched_then_restored_in_the_history_is_refused(self):
        self.rename()
        self.references()
        declarations = self.read()
        declarations[OTHER]["lot"] = 1
        self.write(declarations)
        _commit(self.root, "hidden")
        frozen = self.redeclare(edit=lambda d: d[OTHER].update(lot=753))
        self.refused(frozen, "is neither a test adaptation")

    def test_a_checksum_replaced_then_restored_in_the_history_is_refused(self):
        # B cx2 (I6) : une empreinte fausse posée puis rétablie, le contrôle
        # final seul l'aurait admise
        self.rename()
        self.references()
        self.redeclare(edit=lambda d: d[self.MIG % "783"].update(checksum="0" * 64))
        declarations = self.read()
        declarations[self.MIG % "783"]["checksum"] = _sha(self.root, self.MIG % "783")
        self.write(declarations)
        self.refused(_commit(self.root, "restored"), "is neither a test adaptation")

    def test_a_checksum_removed_then_restored_in_the_history_is_refused(self):
        self.rename()
        self.references()
        self.redeclare(edit=lambda d: d[self.MIG % "783"].pop("checksum"))
        declarations = self.read()
        declarations[self.MIG % "783"]["checksum"] = _sha(self.root, self.MIG % "783")
        self.write(declarations)
        self.refused(_commit(self.root, "restored"), "is neither a test adaptation")

    def test_the_key_moved_then_the_checksum_in_two_steps(self):
        # pas légitime : la clé suit le renommage avec l'ancienne empreinte,
        # puis l'empreinte du fichier renuméroté
        self.rename()
        self.references()
        declarations = self.read()
        entry = declarations.pop(self.MIG % "784")
        entry["restore"] = self.ROLL % "783"
        declarations[self.MIG % "783"] = entry
        self.write(declarations)
        _commit(self.root, "key")
        declarations = self.read()
        declarations[self.MIG % "783"]["checksum"] = _sha(self.root, self.MIG % "783")
        self.write(declarations)
        ok, why, adaptation = self.carriable(_commit(self.root, "checksum"))
        self.assertTrue(ok and adaptation, why)

    def test_an_unreadable_declaration_is_refused(self):
        self.rename()
        self.references()
        self.redeclare()
        _put(self.root, POLICY, "{not json\n")
        self.refused(_commit(self.root, "broken"), POLICY + " is changed beyond")

    def test_the_rules(self):
        policy = {"schema": "s", "declarations": {
            "m/1_a.sql": {"checksum": "c1", "restore": "r/1_restore.sql", "lot": 7}}}
        renamed = {"m/1_a.sql": ("m/2_a.sql", "1", "2")}
        self.assertEqual(
            verdict_carry._redeclared(policy, renamed, lambda key, new, found: "c2"),
            {"schema": "s", "declarations": {
                "m/2_a.sql": {"checksum": "c2", "restore": "r/2_restore.sql", "lot": 7}}})
        self.assertIsNone(verdict_carry._redeclared(policy, renamed, lambda *_: None))
        both = {"schema": "s", "declarations": dict(policy["declarations"], **{
            "m/2_a.sql": {"checksum": "c2"}})}
        self.assertIsNone(verdict_carry._redeclared(both, renamed, None))
        self.assertIsNone(verdict_carry._declarations(b"[]"))
        self.assertIsNone(verdict_carry._declarations(b'{"declarations": []}'))

