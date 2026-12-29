# SPDX-License-Identifier: AGPL-3.0-only
"""#11406 : la demande de prod quotidienne, horloge simulée.

Une demande à l'heure dite, aucune en double, remplacement d'une demande
dépassée, rattrapage d'un hôte éteint, chacun des trois motifs d'absence ;
un projet sans réglage ne change rien. Remplacement et reprise : l'ancienne
demande est remplacée par `supersedes` (nouvelle décision liée, retrait
`withdrawn.replaced_by`), le dépôt et le constat du jour sont une seule
transaction ; une demande d'un autre demandeur n'est jamais doublée, son
titulaire est coordonné par courrier idempotent."""
from __future__ import annotations

import copy
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

from ameesh import decisions, mechanics, prod_go, prod_request as pr, work
from ameesh.mechanics import ProdRequest
from . import test_l124_decisions as fixtures

SETTING = ProdRequest(time="17:00", timezone="Asia/Manila")
A = pr.Candidate("11fw", "a" * 40, key=(11, "fw"))
B = pr.Candidate("11fx", "b" * 40, key=(11, "fx"))


def manila(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=ZoneInfo("Asia/Manila")).timestamp()


class TestSlot(unittest.TestCase):
    def test_slot_is_the_latest_due_local_time(self):
        self.assertEqual(pr.slot(SETTING, manila(29, 17)), (manila(29, 17), "2026-12-29"))
        self.assertEqual(pr.slot(SETTING, manila(29, 23)), (manila(29, 17), "2026-12-29"))
        # avant l'heure : le créneau de la veille, jamais une demande en avance
        self.assertEqual(pr.slot(SETTING, manila(30, 16, 59)), (manila(29, 17), "2026-12-29"))


class TestDecide(unittest.TestCase):
    def test_project_without_setting_changes_nothing(self):
        self.assertEqual(pr.decide(None, manila(29, 17), (), pr.Facts(candidates=(A,))).action,
                         "off")

    def test_one_request_at_due_time_and_no_duplicate(self):
        plan = pr.decide(SETTING, manila(29, 17), (), pr.Facts(candidates=(A,)))
        self.assertEqual((plan.action, plan.day, plan.candidate, plan.replaces),
                         ("ask", "2026-12-29", A, ()))
        self.assertEqual(plan.line("nexlink"), "nexlink 2026-12-29 : demande de prod 11fw")
        # second passage le même jour : rien
        again = pr.decide(SETTING, manila(29, 18), ("2026-12-29",), pr.Facts(candidates=(A,)))
        self.assertEqual(again.action, "done")
        # le lendemain, la demande encore ouverte pour la même version : rien de nouveau
        next_day = pr.decide(SETTING, manila(30, 17), ("2026-12-29",), pr.Facts(
            candidates=(A,), pending=({"id": 7, "sha": A.sha, "version": "11fw"},)))
        self.assertEqual((next_day.action, next_day.reason), ("skip", pr.NOTHING_NEW))
        self.assertIn("#7", next_day.detail)

    def test_newer_attested_version_replaces_the_open_request(self):
        plan = pr.decide(SETTING, manila(30, 17), ("2026-12-29",), pr.Facts(
            candidates=(A, B), pending=({"id": 7, "sha": A.sha, "version": "11fw"},)))
        self.assertEqual((plan.action, plan.candidate, plan.replaces), ("ask", B, (7,)))
        self.assertEqual(plan.line("nexlink"),
                         "nexlink 2026-12-30 : demande de prod 11fx, remplace #7")

    def test_host_off_at_due_time_catches_up_at_first_pass(self):
        # hôte éteint le 29 à 17:00, rallumé le 30 à 09:00 (avant l'heure)
        plan = pr.decide(SETTING, manila(30, 9), ("2026-12-28",), pr.Facts(candidates=(A,)))
        self.assertEqual((plan.action, plan.day), ("ask", "2026-12-29"))
        # avant l'heure du premier jour réglé, la veille fermée : rien
        self.assertEqual(pr.decide(SETTING, manila(30, 9), ("2026-12-29",),
                                   pr.Facts(candidates=(A,))).action, "done")

    def test_each_absence_reason_is_one_line(self):
        cases = (
            (pr.Facts(), pr.NOTHING_NEW),
            (pr.Facts(candidates=(A,), incident="lot #9 : api 5xx"), pr.INCIDENT),
            (pr.Facts(candidates=(A, B), negative={"11fx": "e2e web rouge"}), pr.NEGATIVE),
        )
        for facts, reason in cases:
            with self.subTest(reason=reason):
                plan = pr.decide(SETTING, manila(29, 17), (), facts)
                self.assertEqual((plan.action, plan.reason), ("skip", reason))
                self.assertTrue(plan.line("nexlink").startswith(
                    "nexlink 2026-12-29 : pas de demande de prod, %s" % reason))


RELEASE = SimpleNamespace(name="nexlink", report="orchestrateur", staging_handoff="bureau",
                          remote="origin", repo="/nonexistent", model="nexlink")
ROLLBACK = "rollback=nexlink-api:nexlink-api-00398-tuy,nexlink-web:nexlink-web-00186-j2k"


class Doc:
    def __init__(self, setting=SETTING):
        self.setting = setting

    def prod_request(self, project):
        return self.setting

    def production_branch(self, project):
        return "main"


class _FakeTx:
    """Transaction factice : restaure l'état mémorisé si une exception sort."""

    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db.tx_enters += 1
        self._saved = copy.deepcopy(self.db.state)
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.db.state.clear()
            self.db.state.update(self._saved)
            self.db.rollbacks += 1
        else:
            self.db.commits += 1
        return False

    def query(self, sql, params=()):
        return self.db.run_query(sql, params)

    def transaction(self, **kwargs):
        return self.db.transaction(**kwargs)


class FakeDb:
    def __init__(self):
        self.state = {
            "closed": (),
            "pending": [],
            "pending_sequence": [],
            "asked": [],
            "withdrawn": [],
            "recorded": [],
            "mails": [],
            "notes": [],
            "rollback": ROLLBACK,
            "previous": None,
            "record_error": None,
            "pending_reads": [],
            "closed_reads": [],
        }
        self.queries = []
        self.tx_enters = 0
        self.commits = 0
        self.rollbacks = 0
        self.tx = _FakeTx(self)

    def transaction(self, **kwargs):
        return self.tx

    def query(self, sql, params=()):
        return self.run_query(sql, params)

    def run_query(self, sql, params=()):
        self.queries.append((sql, params))
        return []


class TestPass(unittest.TestCase):
    """La passe réelle, ses lectures et écritures remplacées."""

    def setUp(self):
        self.db = FakeDb()
        self.state = self.db.state
        patches = [
            mock.patch.object(pr, "closed_days", self.read_closed),
            mock.patch.object(pr, "pending_requests", self.read_pending),
            mock.patch.object(pr, "open_incident", lambda db, p: None),
            mock.patch.object(pr, "candidates", lambda *a: (A, B)),
            mock.patch.object(pr, "negative_tests", lambda *a: {}),
            mock.patch.object(pr, "go_lot", lambda *a: 42),
            mock.patch.object(pr, "served_revisions", lambda db, lot: self.state["rollback"]),
            mock.patch.object(pr, "change_lines", lambda *a, **k: (["- Merge #1 « x »"], 3)),
            mock.patch.object(pr, "migration_lines", lambda *a: []),
            mock.patch.object(pr, "record", self.fake_record),
            mock.patch("ameesh.work.existing_by_unique_ref",
                       lambda db, ref: self.state["previous"]),
            mock.patch("ameesh.work.events_noted", lambda db, lot, prefix: [
                {"note": n} for n in self.state["notes"] if n.startswith(prefix)]),
            mock.patch("ameesh.work.note",
                       lambda db, lot, text, **k: self.state["notes"].append(text)),
            mock.patch("ameesh.mail.send", self.fake_mail),
            mock.patch("ameesh.decisions.ask", self.fake_ask),
            mock.patch("ameesh.decisions.withdraw", self.fake_withdraw),
            mock.patch("ameesh.prod_go.max_hours", lambda cfg: 24),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def read_closed(self, db, project, day):
        self.state["closed_reads"].append(db)
        return tuple(self.state["closed"])

    def read_pending(self, db, project, now):
        self.state["pending_reads"].append(db)
        if self.state["pending_sequence"]:
            return self.state["pending_sequence"].pop(0)
        return tuple(self.state["pending"])

    def fake_record(self, db, project, plan, **data):
        self.state["recorded"].append((db, plan.line(project), data))
        if self.state["record_error"] is not None:
            raise self.state["record_error"]

    def fake_mail(self, db, sender, recipient, body, **kwargs):
        key = kwargs.get("idempotency_key")
        if key is not None and any(
                r == recipient and k.get("idempotency_key") == key
                for r, _b, k in self.state["mails"]):
            return None  # idempotence du courrier réel : même clé, même envoi
        self.state["mails"].append((recipient, body, kwargs))
        return len(self.state["mails"])

    def fake_ask(self, cfg, db, **kwargs):
        self.state["asked"].append((db, kwargs))
        decision_id = 900 + len(self.state["asked"])
        match = prod_go.LINE.search(kwargs.get("question") or "")
        if match:
            old = kwargs.get("supersedes")
            if old is not None:
                self.fake_withdraw(cfg, db, old, requester=kwargs.get("requester"),
                                   why="superseded by decision #%d" % decision_id,
                                   replaced_by=decision_id)
            self.state["pending"].append({
                "id": decision_id, "sha": match.group(2),
                "version": match.group(3).removeprefix("release-"),
                "requester": kwargs.get("requester")})
        return {"id": decision_id}

    def fake_withdraw(self, cfg, db, decision_id, **kwargs):
        self.state["withdrawn"].append((db, decision_id, kwargs["requester"],
                                         kwargs.get("why"), kwargs.get("replaced_by")))
        self.state["pending"] = [
            item for item in self.state["pending"] if int(item["id"]) != int(decision_id)]

    def run_pass(self, now=None, **kwargs):
        return pr.run_project(None, self.db, RELEASE, kwargs.pop("doc", Doc()),
                              now=now or manila(29, 17, 1), provider=object(), **kwargs)

    def test_project_without_setting_writes_nothing(self):
        self.assertEqual(self.run_pass(doc=Doc(None))["action"], "off")
        self.assertEqual((self.state["recorded"], self.state["asked"],
                          self.state["mails"]), ([], [], []))

    def test_request_is_a_valid_prod_go_on_the_go_lot(self):
        result = self.run_pass()
        self.assertEqual((result["action"], result["lot"], result["decision"]),
                         ("ask", 42, 901))
        ask_db, ask = self.state["asked"][0]
        self.assertIs(ask_db, self.db.tx)
        self.assertEqual((ask["lot"], ask["requester"], ask["needs_signature"]),
                         ("42", "orchestrateur", True))
        self.assertNotIn("supersedes", ask)
        options = [{"key": o.split("=", 1)[0]} for o in ask["options"]]
        with mock.patch("ameesh.prod_go.max_hours", lambda cfg: 24):
            rule = prod_go.validate_request(None, ask["question"], options, "nexlink",
                                            now=manila(29, 17, 1))
        self.assertEqual((rule["sha"], rule["version"]), (B.sha, "release-11fx"))
        self.assertIn(ROLLBACK, ask["question"])
        self.assertNotIn("supersedes", ask["question"])
        self.assertEqual(self.state["recorded"][0][1],
                         "nexlink 2026-12-29 : demande de prod 11fx")
        self.assertIs(self.state["recorded"][0][0], self.db.tx)
        self.assertEqual((self.db.tx_enters, self.db.commits, self.db.rollbacks),
                         (1, 1, 0))

    def test_newer_version_supersedes_own_open_request_then_asks_once(self):
        old = {"id": 7, "sha": A.sha, "version": "11fw", "requester": "orchestrateur"}
        self.state["pending"] = [old]
        result = self.run_pass()
        self.assertEqual((result["action"], result["decision"]), ("ask", 901))
        self.assertEqual(len(self.state["asked"]), 1)
        ask = self.state["asked"][0][1]
        self.assertEqual(ask["supersedes"], 7)
        self.assertIn("Remplace la demande #7 (supersedes", ask["question"])
        self.assertIn("supersedes", ask["question"])
        # le retrait fait partie du dépôt (ask) et porte le lien structuré
        self.assertEqual([(i, r, by) for _db, i, r, _w, by in self.state["withdrawn"]],
                         [(7, "orchestrateur", 901)])
        self.assertIs(self.state["asked"][0][0], self.db.tx)
        self.assertEqual(self.state["mails"], [])
        recorded = self.state["recorded"][0]
        self.assertEqual(recorded[1],
                         "nexlink 2026-12-29 : demande de prod 11fx, remplace #7")
        self.assertEqual(recorded[2]["withdrawn"], [7])
        self.assertEqual(recorded[2]["supersedes"], 7)
        # une seule demande reste ouverte : la nouvelle
        self.assertEqual([(p["id"], p["sha"]) for p in self.state["pending"]],
                         [(901, B.sha)])

    def test_foreign_pending_blocks_new_request_until_holder_withdraws(self):
        old = {"id": 7, "sha": A.sha, "version": "11fw", "requester": "orchestrateur"}
        foreign = {"id": 8, "sha": "c" * 40, "version": "11fv", "requester": "pilote"}
        self.state["pending"] = [old, foreign]
        result = self.run_pass()
        self.assertEqual((result["action"], result["pending"]), ("wait-holder", [8]))
        # notre ancienne demande est retirée ; aucune nouvelle n'est déposée
        self.assertEqual([i for _db, i, _r, _w, _by in self.state["withdrawn"]], [7])
        self.assertEqual(self.state["asked"], [])
        self.assertEqual(self.state["recorded"], [])
        self.assertEqual([(p["id"], p["requester"]) for p in self.state["pending"]],
                         [(8, "pilote")])
        self.assertEqual(len(self.state["mails"]), 1)
        recipient, body, meta = self.state["mails"][0]
        self.assertEqual(recipient, "pilote")
        self.assertIn("#8", body)
        self.assertIn("11fx", body)
        key = meta["idempotency_key"]
        self.assertEqual(key, "prod-request-replace:nexlink:8:" + B.sha)
        self.assertEqual((self.db.tx_enters, self.db.commits, self.db.rollbacks),
                         (1, 1, 0))
        # second passage sans retrait : même courrier (idempotent), toujours rien
        again = self.run_pass(now=manila(29, 18))
        self.assertEqual(again["action"], "wait-holder")
        self.assertEqual(self.state["asked"], [])
        self.assertEqual(self.state["recorded"], [])
        self.assertEqual(len(self.state["mails"]), 1)
        # dès que le titulaire retire sa demande, la passe dépose la nouvelle
        self.state["pending"] = []
        unblocked = self.run_pass(now=manila(29, 19))
        self.assertEqual((unblocked["action"], unblocked["decision"]), ("ask", 901))
        self.assertEqual(len(self.state["asked"]), 1)
        self.assertEqual(self.state["mails"][0][2]["idempotency_key"], key)
        self.assertEqual(len(self.state["mails"]), 1)

    def test_race_same_sha_before_lock_records_skip_not_duplicate(self):
        same = {"id": 9, "sha": B.sha, "version": "11fx", "requester": "orchestrateur"}
        self.state["pending_sequence"] = [(), (same,)]
        result = self.run_pass()
        self.assertEqual(result["action"], "skip")
        self.assertEqual(self.state["asked"], [])
        self.assertEqual(self.state["withdrawn"], [])
        line = self.state["recorded"][0][1]
        self.assertIn("demande #9 déjà ouverte pour 11fx", line)
        self.assertIs(self.state["recorded"][0][0], self.db.tx)
        self.assertEqual((self.db.tx_enters, self.db.commits), (1, 1))

    def test_failed_record_rolls_back_withdraw_ask_and_day_then_retry_succeeds(self):
        old = {"id": 7, "sha": A.sha, "version": "11fw", "requester": "orchestrateur"}
        self.state["pending"] = [old]
        self.state["record_error"] = RuntimeError("interruption avant commit")
        with self.assertRaisesRegex(RuntimeError, "interruption avant commit"):
            self.run_pass()
        # tout a été annulé : l'ancienne demande reste la seule ouverte, jour ouvert
        self.assertEqual(self.state["pending"], [old])
        self.assertEqual((self.state["asked"], self.state["withdrawn"],
                          self.state["recorded"]), ([], [], []))
        self.assertEqual((self.db.tx_enters, self.db.commits, self.db.rollbacks),
                         (1, 0, 1))
        # reprise : un seul dépôt, l'ancienne retirée, le jour constaté
        self.state["record_error"] = None
        result = self.run_pass()
        self.assertEqual((result["action"], result["decision"]), ("ask", 901))
        self.assertEqual(self.state["asked"][0][1]["supersedes"], 7)
        self.assertEqual([(i, by) for _db, i, _r, _w, by in self.state["withdrawn"]],
                         [(7, 901)])
        self.assertEqual([(p["id"], p["sha"]) for p in self.state["pending"]],
                         [(901, B.sha)])
        self.assertEqual(len(self.state["recorded"]), 1)
        self.assertEqual(self.state["recorded"][0][2]["supersedes"], 7)
        self.assertEqual((self.db.commits, self.db.rollbacks), (1, 1))

    def test_unknown_rollback_is_asked_once_to_the_bureau_never_assumed(self):
        self.state["rollback"] = None
        for _ in range(2):
            self.assertEqual(self.run_pass()["action"], "wait-rollback")
        self.assertEqual([r for r, _b, _k in self.state["mails"]], ["bureau"])
        self.assertEqual(self.state["mails"][0][2]["idempotency_key"],
                         "prod-request-rollback:42")
        self.assertEqual((self.state["asked"], self.state["recorded"]), ([], []))
        self.state["rollback"] = ROLLBACK
        self.assertEqual(self.run_pass()["action"], "ask")

    def test_closed_day_and_answered_version_deposit_nothing(self):
        self.state["closed"] = ("2026-12-29",)
        self.assertEqual(self.run_pass()["action"], "done")
        self.state["closed"] = ()
        self.state["previous"] = {"id": 11405, "state": "intake"}
        with mock.patch.object(pr, "asked_on", lambda *a: (271483, "answered")):
            result = self.run_pass()
        self.assertEqual(result["action"], "skip")
        self.assertIn("#271483 answered", result["line"])
        self.assertEqual(self.state["asked"], [])

    def test_plan_mode_writes_nothing(self):
        result = self.run_pass(apply=False)
        self.assertEqual((result["action"], result["plan"]), ("ask", True))
        self.assertEqual((self.state["recorded"], self.state["asked"],
                          self.state["mails"], self.state["notes"]), ([], [], [], []))
        self.assertEqual(self.db.tx_enters, 0)


class TestChangeLines(unittest.TestCase):
    """#11467 : les fusions de train se lisent « #<lot> <titre> »."""

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, message):
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def test_train_merges_show_lot_and_title_with_subject_fallback(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(tmp.cleanup)
        self.repo = tmp.name
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        base = self.commit("base")
        self.commit("Integration train\n\nameesh-work: 101\nameesh-work: 102")
        self.commit("Integration train\n\nameesh-work: 102")
        self.commit("Release 11fz : notes")
        sha = self.commit("Merge #7 « correctif »")
        titles = {101: "Paiement : reçu  lisible", 102: "Carte hors ligne"}
        release = SimpleNamespace(repo=self.repo)
        with mock.patch("ameesh.work.get",
                        lambda db, lot: {"title": titles[lot]} if lot in titles else None):
            lines, ahead = pr.change_lines(release, sha, base, db=object())
        self.assertEqual(ahead, 4)
        # du plus récent au plus ancien, un lot une fois
        self.assertEqual(lines, ["- Merge #7 « correctif »", "- #102 Carte hors ligne",
                                 "- #101 Paiement : reçu lisible"])
        # sans fusion lisible : repli sur tous les sujets
        lines, _ = pr.change_lines(release, self.git("rev-parse", "HEAD~1"),
                                   self.git("rev-parse", "HEAD~2"), db=object())
        self.assertEqual(lines, ["- Release 11fz : notes"])


class TestReplacementTransaction(fixtures._Base):
    """La transaction réelle : retrait, dépôt et constat, ou tout annulé."""

    def setUp(self):
        super().setUp()
        self.now = manila(29, 17, 1)
        patch = mock.patch.object(mechanics, "configured",
                                  return_value=SimpleNamespace(prod_go_max_hours=24))
        patch.start()
        self.addCleanup(patch.stop)
        self.db.execute("UPDATE work_items SET app = 'nexlink', title = %s WHERE id = %s",
                        ("prod nexlink 11fx : go owner", self.lot["id"]))
        old_lot = work.add(self.db, title="prod nexlink 11fw : go owner", assignee="dev1")
        self.db.execute("UPDATE work_items SET app = 'nexlink' WHERE id = %s",
                        (old_lot["id"],))
        work.move(self.db, old_lot["id"], "build")
        self.old_lot = old_lot["id"]
        options = ["a=Go complet", "b=Pas de prod"]
        old_question = self.prod_go_question(A.sha, "11fw", self.now + 3600)
        self.old = decisions.ask(self.cfg, self.db, requester="orch",
                                 question=old_question, lot=str(self.old_lot),
                                 options=options, needs_signature=True, now=self.now)
        self.release = SimpleNamespace(name="nexlink", report="orch",
                                       staging_handoff="dev1", remote="origin",
                                       repo="/nonexistent", model="nexlink")
        self.provider = object()

    @staticmethod
    def prod_go_question(sha, version, until):
        stamp = datetime.fromtimestamp(until, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return ("Production nexlink\nprod-go/1 project=nexlink sha=%s version=release-%s "
                "deploy=a migrations=- merge=a until=%s\nrollback=api:rev" %
                (sha, version, stamp))

    def run_project(self, rollback=ROLLBACK):
        patches = [
            mock.patch.object(pr, "open_incident", lambda db, p: None),
            mock.patch.object(pr, "candidates", lambda *a: (A, B)),
            mock.patch.object(pr, "negative_tests", lambda *a: {}),
            mock.patch.object(pr, "go_lot", lambda *a: self.lot["id"]),
            mock.patch.object(pr, "served_revisions", lambda db, lot: rollback),
            mock.patch.object(pr, "change_lines", lambda *a, **k: (["- Merge #1 « x »"], 3)),
            mock.patch.object(pr, "migration_lines", lambda *a: []),
            mock.patch("ameesh.work.existing_by_unique_ref", lambda db, ref: None),
        ]
        for patch in patches:
            patch.start()
        try:
            return pr.run_project(self.cfg, self.db, self.release, Doc(),
                                  now=self.now, provider=self.provider)
        finally:
            for patch in reversed(patches):
                patch.stop()

    def test_real_transaction_rolls_back_then_replaces_in_one_commit(self):
        with mock.patch.object(pr, "record", side_effect=RuntimeError("panic avant commit")):
            with self.assertRaisesRegex(RuntimeError, "panic avant commit"):
                self.run_project()
        self.assertEqual(decisions.get(self.db, self.old["id"])["state"], "pending")
        pending = pr.pending_requests(self.db, "nexlink", self.now)
        self.assertEqual([(p["id"], p["sha"]) for p in pending],
                         [(self.old["id"], A.sha)])
        self.assertEqual(pr.closed_days(self.db, "nexlink", pr.slot(SETTING, self.now)[1]),
                         ())
        result = self.run_project()
        self.assertEqual((result["action"], result["lot"]), ("ask", self.lot["id"]))
        self.assertEqual(decisions.get(self.db, self.old["id"])["state"], "withdrawn")
        pending = pr.pending_requests(self.db, "nexlink", self.now)
        self.assertEqual([(p["id"], p["sha"], p["version"]) for p in pending],
                         [(result["decision"], B.sha, "11fx")])
        self.assertEqual(pr.closed_days(self.db, "nexlink", result["day"]), (result["day"],))
        replacement = decisions.get(self.db, result["decision"])
        self.assertEqual(replacement["supersedes"], self.old["id"])
        self.assertIsNone(replacement["supersedes_option"])
        old_view = decisions.get(self.db, self.old["id"])
        self.assertEqual(old_view["state"], "withdrawn")
        self.assertEqual(old_view["withdrawn"]["replaced_by"], result["decision"])
        self.assertEqual(old_view["withdrawn"]["why"],
                         "superseded by decision #%d" % result["decision"])
        self.assertIn("replaced by decision #%d" % result["decision"],
                      "\n".join(decisions.format_view(old_view)))


    def go_lots(self, old_version="11fw"):
        """Les lots de go réels : `self.lot` pour 11fx, `self.old_lot` pour 11fw."""
        # le constat du jour d'un test voisin (rétention des événements) ne
        # ferme pas ce jour-ci : le jour n'est pas l'objet de ces tests
        patch = mock.patch.object(pr, "closed_days", lambda db, project, day: ())
        patch.start()
        self.addCleanup(patch.stop)
        self.db.execute("UPDATE work_items SET unique_ref = %s WHERE id = %s",
                        (pr.go_ref("nexlink", "11fx"), self.lot["id"]))
        self.db.execute("UPDATE work_items SET unique_ref = %s WHERE id = %s",
                        (pr.go_ref("nexlink", old_version), self.old_lot))

        class Provider:
            @staticmethod
            def release_tags(release):
                return {"11fv": "c" * 40, "11fw": A.sha, "11fx": B.sha}

            @staticmethod
            def version_key(version):
                return (11, version[2:])
        self.provider = Provider()

    def test_replaced_go_lot_with_pending_request_is_closed_after_the_new_ask(self):
        # #11467 : la demande 11fw est retirée avec replaced_by, son lot fermé
        # avec un renvoi vers le lot de 11fx
        self.go_lots()
        result = self.run_project()
        self.assertEqual(result["action"], "ask")
        old_view = decisions.get(self.db, self.old["id"])
        self.assertEqual((old_view["state"], old_view["withdrawn"]["replaced_by"]),
                         ("withdrawn", result["decision"]))
        old = work.get(self.db, self.old_lot)
        self.assertIn(old["state"], work.TERMINAL)
        self.assertEqual(old["superseded_by"], self.lot["id"])
        self.assertNotIn(work.get(self.db, self.lot["id"])["state"], work.TERMINAL)

    def test_replaced_go_lot_waiting_its_rollback_note_is_closed_at_once(self):
        # #11467 (cas #11465) : le lot 11fw attendait sa note rollback=, sans
        # demande ; 11fx attestée le remplace dès la passe, avant toute demande
        decisions.withdraw(self.cfg, self.db, self.old["id"], requester="orch",
                           now=self.now)
        self.go_lots()
        with mock.patch("ameesh.mail.send", lambda *a, **k: None):
            result = self.run_project(rollback=None)
        self.assertEqual(result["action"], "wait-rollback")
        old = work.get(self.db, self.old_lot)
        self.assertIn(old["state"], work.TERMINAL)
        self.assertEqual(old["superseded_by"], self.lot["id"])


if __name__ == "__main__":
    unittest.main()
