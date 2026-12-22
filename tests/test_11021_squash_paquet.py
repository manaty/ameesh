# SPDX-License-Identifier: AGPL-3.0-only
"""#11021 — paquet fusionné en squash : les unités sont livrées par preuve de contenu.

#8089 : le paquet `h-20261222-04` a été fusionné en squash (`3f676c671…`).
Les unités #11006/#11010/#11011 restaient `validated` (le commit de
composition n'était pas ancêtre de la cible), et #11006 était refusé
« no author » par la porte de fusion, son contenu étant déjà dans la cible.
La preuve est le SHA de fusion du porteur (`work_items.branch` =
`integration/paquet*`, jalon `merged`) et le contenu gelé de chaque unité,
comparé mode+objet dans l'arbre de cette fusion ; jamais le seul sujet d'un
commit.
"""
from __future__ import annotations

import os
import types
import unittest
from unittest import mock

from ameesh import (lot_class, merge_queue, packet_candidates, packet_close,
                    packet_reviews, packet_snapshot, plan_git, storage, work)

from .support import patch_families
from .test_canon import git, write
from .test_plan import _PlanDb


class ContentPresentTest(unittest.TestCase):
    """`content_present` : lecture positive du diff gelé dans la cible."""

    def setUp(self) -> None:
        import tempfile
        import shutil
        self.tmp = tempfile.mkdtemp(prefix="ameesh-11021-content-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "depot")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        self.base = self.commit({"a.txt": "base\n", "gone.txt": "gone\n"},
                                "base")
        self.frozen = None

    def commit(self, changes: dict, message: str) -> str:
        for path, text in changes.items():
            write(self.repo, path, text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def squash_unit(self, changes: dict) -> tuple[str, str]:
        git(self.repo, "checkout", "-q", "-b", "integration/paquet-test", "main")
        frozen = self.commit(changes, "unité")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "merge", "-q", "--squash", "integration/paquet-test")
        git(self.repo, "commit", "-q", "-m", "Paquet h-test — 1 unité (#9001)")
        merge = git(self.repo, "rev-parse", "HEAD")
        with self.assertRaises(AssertionError):
            git(self.repo, "merge-base", "--is-ancestor", frozen, "main")
        return frozen, merge

    def test_squashed_content_is_present_without_ancestry(self):
        frozen, merge = self.squash_unit({
            "a.txt": "base\nnew\n", "b.txt": "b\n", "gone.txt": None})
        found = plan_git.content_present(self.repo, frozen, "main")
        self.assertTrue(found["present"], found)
        self.assertEqual(found["files"], ["a.txt", "b.txt", "gone.txt"])
        self.assertEqual(found["missing"], [])
        self.assertEqual(found["base"], self.base)
        self.assertIn("all 3 changed path(s) present", found["detail"])
        explicit = plan_git.content_present(self.repo, frozen, merge,
                                            base=self.base)
        self.assertTrue(explicit["present"], explicit)

    def test_modified_after_squash_is_not_present(self):
        frozen, merge = self.squash_unit({
            "a.txt": "base\nnew\n", "b.txt": "b\n"})
        self.commit({"b.txt": "different\n"}, "cible modifiée après le paquet")
        found = plan_git.content_present(self.repo, frozen, "main")
        self.assertFalse(found["present"], found)
        self.assertEqual(found["missing"], ["b.txt"])
        self.assertIn("1/2 changed path(s) absent", found["detail"])

    def test_deleted_path_reintroduced_in_target_is_not_present(self):
        frozen, _merge = self.squash_unit({"gone.txt": None})
        self.commit({"gone.txt": "revenue\n"}, "retour du fichier")
        found = plan_git.content_present(self.repo, frozen, "main")
        self.assertFalse(found["present"], found)
        self.assertEqual(found["missing"], ["gone.txt"])

    def test_empty_diff_is_never_a_proof(self):
        for kwargs in ({}, {"base": self.base}):
            with self.subTest(kwargs=kwargs):
                found = plan_git.content_present(self.repo, self.base, "main",
                                                 **kwargs)
                self.assertFalse(found["present"], found)
                self.assertIn("empty diff", found["detail"])
        head = git(self.repo, "rev-parse", "main")
        self.assertFalse(plan_git.content_present(self.repo, head, "main")["present"])

    def test_unreadable_inputs_are_absent_without_raising(self):
        cases = [
            (self.repo, "f" * 40, "main", None, "not in the repository"),
            (self.repo, self.base, "no-such-target", None, "not found"),
            (self.repo, self.base, "main", "f" * 40, "base"),
            (os.path.join(self.tmp, "absent"), self.base, "main", None, ""),
        ]
        for repo, sha, target, base, expected in cases:
            with self.subTest(sha=sha[:8], target=target):
                found = plan_git.content_present(repo, sha, target, base=base)
                self.assertFalse(found["present"], found)
                self.assertTrue(found["detail"])
                if expected:
                    self.assertIn(expected, found["detail"])

    def test_merged_milestone_never_becomes_a_freeze(self):
        only = plan_git.freeze_candidate(
            [{"id": 1, "kind": "merged", "sha": self.base, "at_ts": 2.0}])
        self.assertEqual(only["sha"], "")
        self.assertIn("no-verdict", only["causes"])
        with_frozen = plan_git.freeze_candidate([
            {"id": 1, "kind": "frozen", "sha": self.base, "at_ts": 1.0},
            {"id": 2, "kind": "merged", "sha": "f" * 40, "at_ts": 3.0}])
        self.assertEqual(with_frozen["sha"], self.base)
        self.assertEqual(with_frozen["origin"], "frozen")


class SquashPacketFixture(_PlanDb):
    """Un paquet composé, puis fusionné en squash dans `main`."""

    def setUp(self) -> None:
        super().setUp()
        self.repo = os.path.join(self.make_tmp(), "depot")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "remote", "add", "origin",
            "https://github.com/Acme/App.git")
        self.base = self.commit("README", "acme\n", "initial")

    def commit(self, path: str, text: str | None, message: str) -> str:
        full = os.path.join(self.repo, path)
        if text is None:
            if os.path.exists(full):
                os.unlink(full)
        else:
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "a", encoding="utf-8") as fh:
                fh.write(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def item(self, title: str, **kwargs) -> dict:
        row = work.add(self.db, title=title, **kwargs)
        for state in ("build", "qa"):
            work.move(self.db, row["id"], state)
        return row

    def freeze(self, item: dict, sha: str) -> None:
        work.milestone(self.db, item["id"], "frozen", sha=sha, actor="ouvrier")

    def squash_package(self, items: list[dict], *, manifest: bool = True):
        git(self.repo, "checkout", "-q", "-b", "integration/paquet-test", "main")
        units = []
        for item in items:
            lot = item["id"]
            source_branch = "lot/%d-test" % lot
            git(self.repo, "checkout", "-q", "-b", source_branch, "main")
            source = self.commit("src/%d.py" % lot, "value = %d\n" % lot,
                                 "lot %d: unit content" % lot)
            git(self.repo, "checkout", "-q", "integration/paquet-test")
            message = ("vehicule test : #%d %s\n\nameesh-work: %d"
                       % (lot, source[:12], lot))
            git(self.repo, "merge", "-q", "--no-ff", "-m", message, source_branch)
            units.append({"lot": lot, "source": source,
                          "unit": git(self.repo, "rev-parse", "HEAD")})
        if manifest:
            rows = ["# Paquet test — composition", "",
                    "## Composition (%d unités)" % len(units), "",
                    "| unité | lot | source | commit | note |",
                    "|---|---|---|---|---|"]
            for index, unit in enumerate(units, start=1):
                rows.append("| %d | #%d | `%s` | `%s` | composition propre |" % (
                    index, unit["lot"], unit["source"], unit["unit"]))
            write(self.repo, "reviews/integration-paquet-test.md",
                  "\n".join(rows) + "\n")
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-q", "-m",
                "manifeste — %d unités" % len(units))
        integration_head = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "merge", "-q", "--squash", "integration/paquet-test")
        git(self.repo, "commit", "-q", "-m",
            "Paquet h-test — %d unités (#9001)" % len(units))
        merge = git(self.repo, "rev-parse", "HEAD")
        return units, integration_head, merge

    def carrier(self, merge: str | None = None, *,
                branch: str = "integration/paquet-test") -> dict:
        row = work.add(self.db, title="paquet h-test")
        work.set_branch(self.db, row["id"], branch, target="main",
                        actor="test", source="test")
        if merge is not None:
            storage.of(self.db).work.add_milestone(
                row["id"], "merged", sha=merge, actor="test", verdict=None,
                note="")
        return row

    def snapshot(self, carrier: dict, units: list[dict], integration_head: str,
                 *, branch: str = "integration/paquet-test") -> dict:
        st = storage.of(self.db).work
        epoch = st.land_lock("test-11021-snapshot", "composer", 300)
        try:
            return st.record_packet_snapshot(
                repository="Acme/App", target="main",
                package_id=carrier["id"], branch=branch,
                head_sha=integration_head, base_sha=self.base,
                payload=packet_snapshot.payload(self.db, [{
                    "work_item_id": unit["lot"],
                    "unit_sha": unit["unit"],
                    "source_sha": unit["source"],
                    "frozen_sha": unit["source"],
                } for unit in units], ""),
                actor="composer", lease_key="test-11021-snapshot",
                lease_owner="composer", lease_epoch=epoch)
        finally:
            st.land_unlock("test-11021-snapshot", "composer", epoch)

    def sync(self, **kwargs) -> dict:
        return packet_close.sync(self.db, self.repo, target="main", **kwargs)

    @staticmethod
    def by_lot(report: dict) -> dict:
        return {row["work_item"]: row for row in report["results"]}


class VehicleAlreadyMergedConstituentTest(unittest.TestCase):
    """#11021 (B de ameesh-cx2) : la porte du paquet accepte un constituant
    dont la tête gelée est déjà ancêtre de la base du paquet (squash), et un
    jalon `merged` ne devient jamais un gel."""

    class _Landings:
        def __init__(self, rows):
            self.rows = rows

        def query(self, _sql, _args=()):
            return self.rows

    def setUp(self) -> None:
        import shutil
        import tempfile
        self.tmp = tempfile.mkdtemp(prefix="ameesh-11021-vehicle-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patch_families(self)
        self.repo = os.path.join(self.tmp, "depot")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        self.commit({"README.md": "base\n"}, "base")

    def commit(self, changes: dict, message: str) -> str:
        for path, text in changes.items():
            write(self.repo, path, text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def composition(self, *, extra: bool = False):
        git(self.repo, "checkout", "-q", "-b", "squashed", "main")
        changes = {"src/app.py": "print(1)\n"}
        if extra:
            changes["src/extra.py"] = "print(2)\n"
        source = self.commit(changes, "member before squash")
        git(self.repo, "checkout", "-q", "main")
        frozen = self.commit({"src/app.py": "print(1)\n"},
                             "packet squash merge on main")
        git(self.repo, "checkout", "-q", "-b", "packet", frozen)
        git(self.repo, "merge", "-q", "--no-ff", "-m",
            "Merge #101 — %s\n\nameesh-work: 101" % source[:12], "squashed")
        head = git(self.repo, "rev-parse", "HEAD")
        rows = [{"work_item_id": 101, "pinned_sha": source}]
        marks = {101: [
            {"id": 1, "kind": "frozen", "sha": source, "at_ts": 1.0},
            {"id": 2, "kind": "verdict", "verdict": "ok", "sha": frozen,
             "actor": "rev1", "at_ts": 2.0},
        ]}
        return head, frozen, source, rows, marks

    def need(self, head: str, base: str, rows: list[dict], marks: dict):
        db = self._Landings(rows)
        with mock.patch("ameesh.review_floor.production_decision_floor",
                        return_value=""), \
                mock.patch.object(packet_reviews.work, "get",
                                  side_effect=lambda _db, lot: {
                                      "id": lot, "app": "ameesh"}), \
                mock.patch.object(
                    packet_reviews.work, "milestones",
                    side_effect=lambda _db, lot: marks[lot]), \
                mock.patch.object(
                    lot_class, "of_lot",
                    return_value={"class": "light", "files": [],
                                  "doubt": False}), \
                mock.patch.object(
                    merge_queue, "review_gate",
                    return_value={"ok": True}):
            return packet_reviews.need(
                db, 999, {"id": 999, "app": "ameesh",
                          "branch": "integration/paquet"},
                marks[101], self.repo, base, head, cfg=None)

    def test_constituent_whose_frozen_head_is_on_squashed_base_is_accepted(self):
        head, frozen, source, rows, marks = self.composition()
        out = self.need(head, frozen, rows, marks)
        self.assertTrue(out["ok"], out.get("why"))
        self.assertEqual(out["required"], 0)
        self.assertEqual(out["own_paths"], [])
        self.assertEqual(out["members"], [{"lot": 101, "source": source}])

    def test_constituent_source_adding_content_beyond_frozen_head_is_refused(self):
        head, frozen, _source, rows, marks = self.composition(extra=True)
        out = self.need(head, frozen, rows, marks)
        self.assertFalse(out["ok"], out)
        self.assertIn("does not carry its frozen head", out["why"])

    def test_merged_milestone_does_not_become_a_member_freeze(self):
        head, frozen, _source, rows, _marks = self.composition()
        marks = {101: [{"id": 1, "kind": "merged", "sha": frozen,
                        "at_ts": 3.0}]}
        out = self.need(head, frozen, rows, marks)
        self.assertFalse(out["ok"], out)
        self.assertIn("no frozen head", out["why"])


class PacketCloseSquashTest(SquashPacketFixture):
    def test_squash_packet_units_are_marked_merged_with_squash_proof(self):
        first, second = self.item("première unité"), self.item("seconde unité")
        units, head, merge = self.squash_package([first, second])
        for item, unit in zip((first, second), units):
            self.freeze(item, unit["source"])
        carrier = self.carrier(merge)
        receipt = self.snapshot(carrier, units, head)

        lots, _manifests = packet_close.units(self.repo, "main", db=self.db)
        rows = [row for row in lots[first["id"]] if row.get("squash_merge")]
        self.assertEqual(len(rows), 1, lots[first["id"]])
        self.assertEqual(rows[0]["squash_merge"], merge)
        self.assertEqual(rows[0]["package_id"], carrier["id"])

        dry = self.by_lot(self.sync(dry_run=True))
        for item in (first, second):
            self.assertEqual(dry[item["id"]]["result"], "would-merge", dry[item["id"]])
            self.assertEqual(dry[item["id"]]["how"], "squash-packet")
            self.assertEqual(dry[item["id"]]["ref"], merge)
            self.assertEqual(work.get(self.db, item["id"])["state"], "qa")

        report = self.sync()
        results = self.by_lot(report)
        self.assertEqual(report["merged"], 2)
        for item, unit in zip((first, second), units):
            self.assertEqual(results[item["id"]]["result"], "merged")
            self.assertEqual(results[item["id"]]["how"], "squash-packet")
            self.assertEqual(results[item["id"]]["ref"], merge)
            self.assertIn("packet-snapshot:%d" % receipt["id"],
                          results[item["id"]]["manifest"])
            row = work.get(self.db, item["id"])
            self.assertEqual(row["state"], "delivered")
            merged = [mark for mark in work.milestones(self.db, item["id"])
                      if mark["kind"] == "merged"]
            self.assertEqual(merged[-1]["sha"], merge)
        self.assertEqual(self.sync()["results"], [])

    def test_squash_merge_for_lot_carries_the_merge_sha(self):
        item = self.item("unité")
        units, head, merge = self.squash_package([item])
        self.freeze(item, units[0]["source"])
        carrier = self.carrier(merge)
        self.snapshot(carrier, units, head)
        proof = packet_close.squash_merge_for_lot(
            self.db, self.repo, "main", merge, item["id"])
        self.assertTrue(proof["merged"], proof)
        self.assertEqual(proof["sha"], merge)
        self.assertEqual(proof["package"], carrier["id"])
        self.assertEqual(proof["branch"], "integration/paquet-test")
        self.assertIn(merge[:12], proof["detail"])

    def test_squash_package_without_manifest_is_nominated_by_carrier(self):
        first, second = self.item("paquet sans manifeste 1"), self.item(
            "paquet sans manifeste 2")
        units, head, merge = self.squash_package([first, second], manifest=False)
        for item, unit in zip((first, second), units):
            self.freeze(item, unit["source"])
        carrier = self.carrier(merge)
        receipt = self.snapshot(carrier, units, head)
        report = self.by_lot(self.sync())
        for item in (first, second):
            self.assertEqual(report[item["id"]]["result"], "merged", report)
            self.assertEqual(report[item["id"]]["how"], "squash-packet")
            self.assertEqual(report[item["id"]]["ref"], merge)
            self.assertIn("packet-snapshot:%d" % receipt["id"],
                          report[item["id"]]["manifest"])
            self.assertEqual(work.get(self.db, item["id"])["state"], "delivered")

    def test_reverted_squash_packet_is_not_marked_merged(self):
        item = self.item("unité annulée")
        units, head, merge = self.squash_package([item])
        self.freeze(item, units[0]["source"])
        carrier = self.carrier(merge)
        self.snapshot(carrier, units, head)
        git(self.repo, "revert", "--no-edit", merge)
        result = self.by_lot(self.sync())[item["id"]]
        self.assertEqual(result["result"], "reverted", result)
        self.assertEqual(result["how"], "reverted")
        self.assertIn("reverts", result["detail"])
        self.assertEqual(work.get(self.db, item["id"])["state"], "qa")
        proof = packet_close.squash_merge_for_lot(
            self.db, self.repo, "main", merge, item["id"])
        self.assertFalse(proof["merged"], proof)
        self.assertIn("reverted", proof["detail"])

    def test_frozen_content_absent_from_squash_merge_stays_open(self):
        item = self.item("unité regelée")
        units, head, merge = self.squash_package([item])
        carrier = self.carrier(merge)
        self.snapshot(carrier, units, head)
        git(self.repo, "checkout", "-q", "-b", "lot/%d-refreeze" % item["id"], "main")
        newer = self.commit("src/%d-extra.py" % item["id"], "extra\n",
                            "nouveau travail après le paquet")
        git(self.repo, "checkout", "-q", "main")
        self.freeze(item, newer)
        result = self.by_lot(self.sync())[item["id"]]
        self.assertEqual(result["result"], "open", result)
        self.assertIn("does not contain frozen content", result["detail"])
        self.assertEqual(work.get(self.db, item["id"])["state"], "qa")
        proof = packet_close.squash_merge_for_lot(
            self.db, self.repo, "main", merge, item["id"])
        self.assertFalse(proof["merged"], proof)
        self.assertIn("not present", proof["detail"])

    def test_no_freeze_packet_is_closed_by_trailer_and_squash_content(self):
        item = self.item("sans gel")
        units, head, merge = self.squash_package([item], manifest=False)
        carrier = self.carrier(merge)
        self.snapshot(carrier, units, head)
        result = self.by_lot(self.sync())[item["id"]]
        self.assertEqual(result["result"], "merged", result)
        self.assertEqual(result["how"], "trailer")
        self.assertEqual(result["ref"], merge)
        self.assertEqual(work.get(self.db, item["id"])["state"], "delivered")

    def test_carrier_branch_outside_packet_prefix_is_not_proof(self):
        item = self.item("porteur d'un autre type")
        units, head, merge = self.squash_package([item])
        self.freeze(item, units[0]["source"])
        carrier = self.carrier(merge, branch="lot/999-other")
        self.snapshot(carrier, units, head)
        self.assertIsNone(packet_close.squash_merge_for_lot(
            self.db, self.repo, "main", merge, item["id"]))
        result = self.by_lot(self.sync())[item["id"]]
        self.assertEqual(result["result"], "open", result)
        self.assertEqual(work.get(self.db, item["id"])["state"], "qa")

    def test_carrier_without_merged_milestone_or_wrong_sha_is_not_proof(self):
        item = self.item("porteur non prouvé")
        units, head, merge = self.squash_package([item], manifest=False)
        self.freeze(item, units[0]["source"])
        carrier = self.carrier(None)
        self.snapshot(carrier, units, head)
        self.assertIsNone(packet_close.squash_merge_for_lot(
            self.db, self.repo, "main", merge, item["id"]))
        # un jalon `merged` sur un SHA qui n'est pas ancêtre de la cible ne
        # prouve rien non plus
        git(self.repo, "checkout", "-q", "-b", "side/unmerged", "main")
        side = self.commit("src/side.py", "side\n", "hors cible")
        git(self.repo, "checkout", "-q", "main")
        storage.of(self.db).work.add_milestone(
            carrier["id"], "merged", sha=side, actor="test", verdict=None,
            note="")
        self.assertIsNone(packet_close.squash_merge_for_lot(
            self.db, self.repo, "main", merge, item["id"]))

    def test_squash_merge_for_lot_refuses_wrong_sha_and_bad_duplicates(self):
        item = self.item("unité")
        units, head, merge = self.squash_package([item])
        self.freeze(item, units[0]["source"])
        carrier = self.carrier(merge)
        self.snapshot(carrier, units, head)
        self.assertIsNone(packet_close.squash_merge_for_lot(
            self.db, self.repo, "main", self.base, item["id"]))
        self.assertIsNone(packet_close.squash_merge_for_lot(
            self.db, self.repo, "main", merge, 999999))
        st = types.SimpleNamespace(work=types.SimpleNamespace(
            get=lambda _lot: "not-a-mapping",
            milestones=lambda *_a, **_kw: []))
        self.assertIsNone(packet_close._carrier_squash_merge(
            st, carrier["id"], "integration/paquet-test", self.repo, merge))
        st2 = types.SimpleNamespace(work=types.SimpleNamespace(
            get=lambda _lot: {"branch": "integration/paquet-test"},
            milestones=lambda *_a, **_kw: "not-a-list"))
        self.assertIsNone(packet_close._carrier_squash_merge(
            st2, carrier["id"], "integration/paquet-test", self.repo, merge))


class DeclaredSquashMergeTest(SquashPacketFixture):
    def item_with_repo(self, title: str) -> dict:
        row = self.item(title)
        git(self.repo, "checkout", "-q", "-b", "lot/%d-test" % row["id"], "main")
        source = self.commit("src/declared-%d.py" % row["id"], "content\n",
                             "lot %d: unit content" % row["id"])
        git(self.repo, "checkout", "-q", "main")
        row = work.get(self.db, row["id"])
        return {"row": row, "branch": "lot/%d-test" % row["id"],
                "source": source}

    def compose_branch_package(self, item: dict):
        lot = item["row"]["id"]
        git(self.repo, "checkout", "-q", "-b", "integration/paquet-test", "main")
        message = ("vehicule test : #%d %s\n\nameesh-work: %d"
                   % (lot, item["source"][:12], lot))
        git(self.repo, "merge", "-q", "--no-ff", "-m", message, item["branch"])
        unit = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "merge", "-q", "--squash", "integration/paquet-test")
        git(self.repo, "commit", "-q", "-m",
            "Paquet h-test — 1 unité (#9001)")
        merge = git(self.repo, "rev-parse", "HEAD")
        return {"lot": lot, "source": item["source"], "unit": unit}, merge

    def declared_item(self, row: dict) -> dict:
        return dict(row, app="ameesh", issue_ref="acme/app#%d" % row["id"],
                    branch_target="main")

    def test_declared_merge_accepts_squash_packet_merge(self):
        setup = self.item_with_repo("unité déclarée")
        unit, merge = self.compose_branch_package(setup)
        row = work.get(self.db, setup["row"]["id"])
        self.freeze(row, setup["source"])
        carrier = self.carrier(merge)
        self.snapshot(carrier, [unit],
                      git(self.repo, "rev-parse", "integration/paquet-test"))
        seen = []
        declared = work._declared_merge_commit(
            self.declared_item(row), merge, repo=self.repo, db=self.db,
            announce=seen.append)
        self.assertEqual(declared, merge)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["how"], "packet squash merge")
        self.assertEqual(seen[0]["sha"], merge)

    def test_declared_merge_preserves_generic_refusal_without_proof(self):
        setup = self.item_with_repo("unité non prouvée")
        unit, merge = self.compose_branch_package(setup)
        row = work.get(self.db, setup["row"]["id"])
        self.freeze(row, setup["source"])
        carrier = self.carrier(merge)
        self.snapshot(carrier, [unit],
                      git(self.repo, "rev-parse", "integration/paquet-test"))
        item = self.declared_item(row)
        with self.assertRaisesRegex(work.WorkError, "does not designate this lot"):
            work._declared_merge_commit(item, self.base, repo=self.repo,
                                        db=self.db)
        with self.assertRaisesRegex(work.WorkError, "does not designate this lot"):
            work._declared_merge_commit(item, merge, repo=self.repo)

    def test_declared_merge_refuses_reverted_or_absent_frozen_content(self):
        setup = self.item_with_repo("unité révoquée")
        unit, merge = self.compose_branch_package(setup)
        row = work.get(self.db, setup["row"]["id"])
        self.freeze(row, setup["source"])
        carrier = self.carrier(merge)
        self.snapshot(carrier, [unit],
                      git(self.repo, "rev-parse", "integration/paquet-test"))
        item = self.declared_item(row)
        git(self.repo, "revert", "--no-edit", merge)
        with self.assertRaisesRegex(work.WorkError,
                                    "packet squash merge .* does not deliver"):
            work._declared_merge_commit(item, merge, repo=self.repo,
                                        db=self.db)
        # le contenu gelé n'est pas dans le paquet (nouveau travail)
        git(self.repo, "revert", "--no-edit", "HEAD")
        git(self.repo, "checkout", "-q", "-b", "lot/%d-refreeze" % row["id"],
            "main")
        newer = self.commit("src/declared-extra.py", "extra\n",
                            "nouveau travail")
        git(self.repo, "checkout", "-q", "main")
        self.freeze(row, newer)
        with self.assertRaisesRegex(work.WorkError,
                                    "packet squash merge .* does not deliver"):
            work._declared_merge_commit(item, merge, repo=self.repo,
                                        db=self.db)


class ReviewGateAlreadyMergedTest(SquashPacketFixture):
    """La porte dit « déjà fusionné » au lieu de « no author »."""

    def gate(self, item: dict, frozen: str, *, content_target: str,
             target: str = "main", base_sha: str | None = None):
        item_row = {"id": item["id"], "assignee": "author",
                    "title": item["title"], "app": "ameesh"}
        with mock.patch.object(merge_queue, "_attribution_on_freeze",
                               return_value=([], [])), \
                mock.patch.object(
                    merge_queue, "_waiver",
                    return_value=(False, "", item_row)):
            return merge_queue.review_gate(
                None, [], frozen, repo=self.repo,
                klass={"class": "light", "doubt": False,
                       "files": [{"path": "src/x.py", "class": "light",
                                  "rule": None}],
                       "light_reviews": 1, "base_sha": base_sha or self.base,
                       "target": target},
                item=item_row, families={}, family_of=lambda _name: "deepseek",
                target=target, content_target=content_target)

    def test_frozen_content_already_in_target_says_deja_fusionne(self):
        item = self.item("unité déjà fusionnée")
        git(self.repo, "checkout", "-q", "-b", "lot/%d-test" % item["id"], "main")
        frozen = self.commit("src/%d.py" % item["id"], "value\n", "unité")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "merge", "-q", "--squash", "lot/%d-test" % item["id"])
        git(self.repo, "commit", "-q", "-m", "Paquet h-test — 1 unité (#9001)")
        out = self.gate(item, frozen, content_target=self.base,
                        target=self.base, base_sha=self.base)
        # aucun candidat ne contient le contenu : refus générique conservé
        self.assertFalse(out["ok"])
        self.assertFalse(out.get("already_merged"))
        self.assertIn("the reading of the frozen range names no author",
                      out["why"])
        main = git(self.repo, "rev-parse", "main")
        out = self.gate(item, frozen, content_target=main)
        self.assertFalse(out["ok"])
        self.assertTrue(out.get("already_merged"), out)
        self.assertIn("already merged — déjà fusionné", out["why"])
        self.assertIn("sync-merges/sync-packets should close this lot",
                      out["why"])
        self.assertNotIn("names no author", out["why"])


class PacketCandidateAlreadyMergedTest(SquashPacketFixture):
    def candidate(self, item: dict, *, frozen: str, branch: str,
                  package_base: str, gate: dict):
        row = work.get(self.db, item["id"])
        marks = work.milestones(self.db, item["id"])
        klass = {"class": "light", "doubt": False, "why": "test",
                 "files": [{"path": "src/%d.py" % item["id"],
                            "class": "light", "rule": None}],
                 "light_reviews": 1, "base_sha": self.base, "target": "main"}
        with mock.patch.object(packet_candidates.lot_class, "of_lot",
                               return_value=klass), \
                mock.patch.object(merge_queue, "review_gate",
                                  return_value=gate) as review:
            entry = packet_candidates._candidate(
                self.db, row, target_branch="main",
                tips={branch: frozen}, where=self.repo,
                package_base=package_base, marks=marks, cfg=None, canons=None)
        return entry, review

    def test_squashed_content_is_already_in_target_not_verdicts_missing(self):
        item = self.item("unité déjà fusionnée")
        git(self.repo, "checkout", "-q", "-b", "lot/%d-test" % item["id"], "main")
        frozen = self.commit("src/%d.py" % item["id"], "value\n", "unité")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "merge", "-q", "--squash", "lot/%d-test" % item["id"])
        git(self.repo, "commit", "-q", "-m", "Paquet h-test — 1 unité (#9001)")
        package_base = git(self.repo, "rev-parse", "main")
        self.freeze(item, frozen)
        branch = "lot/%d-test" % item["id"]
        work.set_branch(self.db, item["id"], branch, target="main",
                        actor="test", source="test")
        gate = {"ok": False, "already_merged": True,
                "why": ("no review verdict ok: the frozen content is already "
                        "contained in target (already merged — déjà fusionné; "
                        "sync-merges/sync-packets should close this lot)")}
        entry, review = self.candidate(item, frozen=frozen, branch=branch,
                                       package_base=package_base, gate=gate)
        self.assertFalse(entry["ready"])
        codes = [cause["code"] for cause in entry["causes"]]
        self.assertEqual(codes, ["already-in-target"], entry)
        self.assertIn("already merged", entry["causes"][0]["detail"])
        self.assertIn("sync-merges/sync-packets", entry["causes"][0]["detail"])
        self.assertEqual(review.call_args.kwargs["content_target"], package_base)
        self.assertIn("sync-packets",
                      packet_candidates.WAITING_GESTURES["already-in-target"])

    def test_verdicts_missing_kept_when_content_not_in_target(self):
        item = self.item("unité non fusionnée")
        git(self.repo, "checkout", "-q", "-b", "lot/%d-test" % item["id"], "main")
        frozen = self.commit("src/%d.py" % item["id"], "value\n", "unité")
        git(self.repo, "checkout", "-q", "main")
        self.freeze(item, frozen)
        branch = "lot/%d-test" % item["id"]
        work.set_branch(self.db, item["id"], branch, target="main",
                        actor="test", source="test")
        gate = {"ok": False, "why": "no review verdict ok on the freeze"}
        entry, _review = self.candidate(item, frozen=frozen, branch=branch,
                                        package_base=self.base, gate=gate)
        self.assertFalse(entry["ready"])
        codes = [cause["code"] for cause in entry["causes"]]
        self.assertIn("verdicts-missing", codes, entry)
        self.assertNotIn("already-in-target", codes, entry)


if __name__ == "__main__":
    unittest.main()
