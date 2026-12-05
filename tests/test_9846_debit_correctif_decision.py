# SPDX-License-Identifier: AGPL-3.0-only
"""#9846 : un correctif qui attend une décision owner n'est pas du travail d'agent.

Témoin de l'auditeur (05/12 12:17Z) : `ameesh debit` annonçait
`idle_agents_with_work = mty-amh-impl-08, fixes [9762]`. Le correctif de #9762
était poussé (f124e6c3c, 37/37 tests) et attendait la décision owner #244690
(due 18:00Z) avant un nouveau gel : c'est une attente humaine explicite
(`AUDITEUR.md`, « Débit d'abord »), pas un correctif d'agent à relancer.

Le correctif reste dû tant qu'aucune décision liée au correctif ni déclaration
de l'auteur ne l'attend ; une décision ouverte sans rapport ne le masque pas.
Une demande encore ouverte, même échue, reste une attente humaine et sa date
reste lisible (sa relance propre la suit).
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import debit, decisions, work

from .support import PgTestCase
from .test_3292_debit import T, H, event, frozen, item, mark, run, verdict

LOT = 9846
AUTHOR = "impl08"
DECISION = 244690
#: La tête bloquée du témoin (`verdict` ci-dessous, préfixe de 12).
BLOCKED_SHA = "a" * 12
#: Le texte réel de l'auteur sur #9762, au 05/12 12:02Z.
NOTE_9762 = (
    "Relecture bloquée (auditeur, gel 84fd23824cbb) : 0634 absente de "
    ".ameesh/staging-migrations.json, la porte staging refusait tout inventaire. "
    "Déclaration ajoutée (checksum 0836ce0b…, lot 9762, rejects_previous_writes "
    "true + justification, décision 244690 option a) ; tête f124e6c3c poussée. "
    "Décision owner signée demandée (#244690, échéance 18:00Z) ; nouveau gel sur "
    "f124e6c3c après signature, puis relecture du delta.")


def decision(*, ident=DECISION, lot=LOT, due_ts=T + 2 * H,
             question="", why=""):
    """Une demande de décision ouverte, telle que `decisions.pending` la rend."""
    return {"id": ident, "state": "pending", "lot": lot, "due_ts": due_ts,
            "owner": "human:smichea", "created_ts": T - 30 * 60,
            "question": question, "why": why, "options": []}


def closed_decision(*, ident=DECISION, lot=LOT, state="answered"):
    """Une demande close, telle qu'une lecture de décisions la rend."""
    return {"id": ident, "state": state, "lot": lot, "due_ts": None,
            "owner": "human:smichea", "created_ts": T - 30 * 60,
            "closed_ts": T - 20 * 60, "question": "", "why": "", "options": []}


def report(*, decisions=(), decision_history=(), note=None, actor=AUTHOR,
           state="qa"):
    """Le lot #9762 : tête gelée, avis bloquant dû, auteur au repos.

    La correction est due sur la tête gelée ; `note` dit ce que l'auteur a
    déclaré sur le lot, `state` l'état lu au journal, `decisions` les demandes
    owner ouvertes et `decision_history` les closes que `read` aurait lues.
    """
    events = [event(LOT, 1, T - 6 * H, mark(LOT, 10, ["reviewer"]))]
    if note is not None:
        events.append(event(LOT, 2, T - 5 * H, note, actor=actor, state=state))
    return run(
        items=[item(LOT, assignee=AUTHOR)],
        milestones=[frozen(LOT, 10, T - 6 * H),
                    verdict(LOT, 11, T - 6 * H + 300, "reviewer", "blocked")],
        events=events,
        agents=[{"name": AUTHOR, "status": "idle",
                 "host": "ameesh-agents-2", "harness": "deepseek"}],
        decisions=decisions, decision_history=decision_history)


def idle(report):
    return {row["agent"]: row for row in report["idle_agents_with_work"]}


class CorrectifDecisionTest(unittest.TestCase):
    def test_sans_decision_le_correctif_reste_du_travail_d_agent(self):
        # Inchangé : rien n'attend l'owner, l'auteur doit traiter l'avis.
        out = report()
        self.assertEqual([row["lot"] for row in out["blocked_reviews"]], [LOT])
        self.assertEqual([row["lot"] for row in out["slow_waits"]], [LOT])
        self.assertEqual(out["human_waits"], [])
        self.assertEqual(idle(out)[AUTHOR]["fixes"], [LOT])

    def test_une_decision_ouverte_liee_par_la_tete_est_humaine(self):
        # La demande cite la tête bloquée : elle porte bien sur ce correctif,
        # la date reste lisible et l'auteur n'est plus annoncé au repos.
        out = report(decisions=[decision(
            question="Approuver la migration au gel %s ?" % BLOCKED_SHA)])
        self.assertEqual(out["slow_waits"], [])
        self.assertEqual(out["totals"]["slow_waits"], 0)
        self.assertEqual([row["lot"] for row in out["human_waits"]], [LOT])
        wait = out["human_waits"][0]
        self.assertEqual(wait["kind"], "blocking_review")
        self.assertTrue(wait["human"])
        self.assertEqual(wait["decision_id"], DECISION)
        self.assertEqual(wait["decision_until_iso"], "2026-10-24T05:20:00Z")
        self.assertEqual(out["idle_agents_with_work"], [])
        text = debit.format_text(out)
        self.assertIn("#%d" % DECISION, text)
        self.assertIn("2026-10-24T05:20:00Z", text)
        self.assertIn("hors --check", text)

    def test_une_decision_nommee_par_l_auteur_est_humaine(self):
        # Le témoin #9762 : l'auteur a écrit sur le lot que le correctif attend
        # la décision #244690. La note nomme la demande : le lien est prouvé,
        # même sans SHA dans la question.
        out = report(decisions=[decision()], note=NOTE_9762)
        self.assertEqual(out["slow_waits"], [])
        self.assertEqual([row["lot"] for row in out["human_waits"]], [LOT])
        self.assertEqual(out["human_waits"][0]["decision_id"], DECISION)
        self.assertEqual(out["idle_agents_with_work"], [])

    def test_une_decision_sans_rapport_ne_masque_pas_le_correctif(self):
        # B de relecture : une décision ouverte sur autre chose ne doit ni
        # retirer le correctif du travail dû ni faire sortir --check 2 à tort
        # pour un humain qu'il n'attend pas.
        out = report(decisions=[decision(question="Faut-il changer le logo ?")])
        self.assertEqual([row["lot"] for row in out["slow_waits"]], [LOT])
        self.assertEqual(out["human_waits"], [])
        self.assertEqual(idle(out)[AUTHOR]["fixes"], [LOT])

    def test_une_decision_echue_reste_humaine_et_sa_date_se_lit(self):
        # Une demande encore ouverte, même échue, est une attente humaine : sa
        # propre relance suit la date, le débit ne relance pas l'auteur et ne
        # sort pas 2 pour lui.
        out = report(decisions=[decision(
            due_ts=T - H, question="Approuver la migration au gel %s ?"
            % BLOCKED_SHA)])
        self.assertEqual(out["slow_waits"], [])
        self.assertEqual([row["lot"] for row in out["human_waits"]], [LOT])
        wait = out["human_waits"][0]
        self.assertEqual(wait["decision_until_iso"], "2026-10-24T02:20:00Z")
        self.assertEqual(out["idle_agents_with_work"], [])
        self.assertIn("2026-10-24T02:20:00Z", debit.format_text(out))

    def test_la_declaration_de_l_auteur_est_humaine(self):
        # Le témoin #9762 : l'auteur a écrit sur le lot que le correctif attend
        # la décision owner. Aucune ligne de décision n'est lue ici : la note
        # déclarative suffit.
        out = report(note=NOTE_9762)
        self.assertEqual(out["slow_waits"], [])
        self.assertEqual([row["lot"] for row in out["human_waits"]], [LOT])
        self.assertEqual(out["idle_agents_with_work"], [])

    def test_une_decision_close_ne_tient_plus_la_declaration(self):
        # B de relecture : la note de l'auteur nomme #244690 et déclare
        # l'attente. Tant que la décision est ouverte, elle tient ; une fois
        # la décision répondue (close), la même note ne doit plus masquer le
        # correctif dû.
        opened = report(decisions=[decision()], note=NOTE_9762)
        self.assertEqual([row["lot"] for row in opened["human_waits"]], [LOT])
        self.assertEqual(opened["idle_agents_with_work"], [])

        out = report(decision_history=[closed_decision()], note=NOTE_9762)
        self.assertEqual([row["lot"] for row in out["slow_waits"]], [LOT])
        self.assertEqual(out["human_waits"], [])
        self.assertEqual(idle(out)[AUTHOR]["fixes"], [LOT])

    def test_une_decision_nommee_sans_etat_retrouve_reste_humaine(self):
        # Choix de conception : une déclaration qui nomme une décision
        # introuvable ne prouve aucune clôture. Elle reste une attente
        # humaine (le doute ne réveille pas un agent pour rien), à la
        # différence d'une décision retrouvée close.
        out = report(note="attente de l'owner : décision #999999 due",
                     decision_history=[closed_decision()])
        self.assertEqual(out["slow_waits"], [])
        self.assertEqual([row["lot"] for row in out["human_waits"]], [LOT])
        self.assertEqual(out["idle_agents_with_work"], [])

    def test_un_numero_de_lot_n_est_pas_une_decision_close(self):
        # Un `#` nu peut nommer le lot lui-même : si un vieil identifiant de
        # décision porte le même nombre, il ne doit pas lever la déclaration.
        out = report(note="attente de l'owner pour le lot #%d" % LOT,
                     decision_history=[closed_decision(ident=LOT)])
        self.assertEqual(out["slow_waits"], [])
        self.assertEqual([row["lot"] for row in out["human_waits"]], [LOT])
        self.assertEqual(out["idle_agents_with_work"], [])

    def test_la_declaration_d_un_autre_agent_ne_suffit_pas(self):
        # « dont l'auteur a déclaré » : la note d'un pilote ne classe pas le
        # correctif de l'auteur en attente humaine.
        out = report(note=NOTE_9762, actor="pilote")
        self.assertEqual([row["lot"] for row in out["slow_waits"]], [LOT])
        self.assertEqual(out["human_waits"], [])
        self.assertEqual(idle(out)[AUTHOR]["fixes"], [LOT])

    def test_une_retenue_attente_owner_tient_aussi_le_correctif(self):
        # La déclaration peut être une retenue du lot (`hold: attente owner`) :
        # elle vaut pour le correctif, qui n'est pas du travail d'agent.
        out = report(note="hold: attente owner : décision #244690 due "
                          "2026-12-05 18:00Z")
        self.assertEqual(out["slow_waits"], [])
        self.assertEqual([row["lot"] for row in out["human_waits"]], [LOT])
        self.assertEqual(out["idle_agents_with_work"], [])

    def test_un_lot_waiting_human_ne_compte_plus_le_correctif_comme_travail(self):
        # Témoin exact du 05/12 : le lot était `waiting_human` (décision
        # #244690 ouverte) et le débit comptait quand même le correctif dans
        # `idle_agents_with_work`.
        out = report(note="decision #244690 requested from human:smichea",
                     state="waiting_human")
        self.assertEqual([row["lot"] for row in out["human_waits"]], [LOT])
        self.assertEqual(out["idle_agents_with_work"], [])


class ReadDecisionWiringTest(PgTestCase):
    """`read` doit passer les demandes ouvertes au calcul, pas les perdre."""

    def test_read_transmet_les_decisions_ouvertes_a_build(self):
        self.db.execute(
            "INSERT INTO agent_registry (name, status, host, harness, responsible) "
            "VALUES (%s, 'idle', 'ameesh-agents-2', 'deepseek', 'human:smichea')",
            (AUTHOR,))
        lot = work.add(self.db, title="lot #%d" % LOT, app="ameesh",
                       assignee=AUTHOR, priority=3)
        ident = int(lot["id"])
        view = decisions.ask(
            self.cfg, self.db, requester=AUTHOR,
            question="Approuver la migration contractante ?",
            options=["a=oui", "b=non"], lot=str(ident),
            due_ts=time.time() + 2 * H)
        seen = {}
        real = debit.build

        def spy(**kwargs):
            seen.update(kwargs)
            return real(**kwargs)

        with mock.patch.object(debit, "build", side_effect=spy):
            debit.read(self.db, cfg=self.cfg, canons=[], installed="1.21.0",
                       jobs=False)
        self.assertEqual([row["id"] for row in seen.get("decisions") or ()],
                         [view["id"]])
        self.assertEqual(seen["decisions"][0]["lot"], ident)

    def test_read_transmet_les_decisions_closes_a_build(self):
        # #9846 : une note d'auteur nomme une décision ; `read` doit lire
        # son état actuel pour prouver qu'elle est close et rendre le
        # correctif dû.
        self.db.execute(
            "INSERT INTO agent_registry (name, status, host, harness, responsible) "
            "VALUES (%s, 'idle', 'ameesh-agents-2', 'deepseek', 'human:smichea')",
            (AUTHOR,))
        lot = work.add(self.db, title="lot #%d" % LOT, app="ameesh",
                       assignee=AUTHOR, priority=3)
        ident = int(lot["id"])
        view = decisions.ask(
            self.cfg, self.db, requester=AUTHOR,
            question="Approuver la migration contractante ?",
            options=["a=oui", "b=non"], lot=str(ident),
            due_ts=time.time() + 2 * H)
        work.note(self.db, ident, "attente de l'owner : décision #%d due"
                  % view["id"], actor=AUTHOR)
        decisions.withdraw(self.cfg, self.db, view["id"], requester=AUTHOR,
                           why="relecture #9846")
        seen = {}
        real = debit.build

        def spy(**kwargs):
            seen.update(kwargs)
            return real(**kwargs)

        with mock.patch.object(debit, "build", side_effect=spy):
            debit.read(self.db, cfg=self.cfg, canons=[], installed="1.21.0",
                       jobs=False)
        self.assertEqual(seen.get("decisions"), [])
        self.assertEqual([row["id"] for row in seen.get("decision_history") or ()],
                         [view["id"]])
        self.assertEqual(seen["decision_history"][0]["state"], "withdrawn")


if __name__ == "__main__":
    unittest.main()
