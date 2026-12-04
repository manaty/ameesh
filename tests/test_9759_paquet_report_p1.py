# SPDX-License-Identifier: AGPL-3.0-only
"""#9759 : report borné de la composition pour un lot P1 (§11 bis).

Constat de la nuit du 03→04/12 : un paquet composé quelques minutes avant la
validation d'un lot le repousse d'un cycle (#9736 validé à 00:18Z, paquet à
00:20Z). Limites de mesh-design #243142 (b) : P1 seulement, verdict attendu
sur une tête gelée depuis moins de 10 min, report de 10 min au plus, une
seule fois par coupure. Les témoins : le report dans ce cas, aucun report
hors de ces limites, pas de second report dans la même coupure.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import packet_defer

from .test_3845_paquet_horaire import NOW, Base, ph

P1 = 9736
FROZEN = "c" * 40


def entry(lot=P1, *, priority=1, frozen_at=NOW - 180, causes=("verdicts-missing",),
          head=FROZEN, declared=FROZEN, ready=False, error=""):
    return {
        "work_item": lot, "priority": priority, "ready": ready, "error": error,
        "published_head": head,
        "freeze": {"declared": {"kind": "frozen", "sha": declared, "at_ts": frozen_at}},
        "causes": [{"code": code, "detail": code} for code in causes],
    }


def payload(*entries):
    return {"target_head": "d" * 40, "candidates": list(entries),
            "ready": [3801, 3807]}


class DecideTest(unittest.TestCase):
    """Les limites, sur la décision pure."""

    def decide(self, *entries, data=None, now=NOW, last=0.0):
        return packet_defer.decide(data, payload(*entries), now=now, last_carrier_ts=last)

    def test_p1_gele_recemment_verdict_attendu_reporte(self):
        decision, state = self.decide(entry())
        self.assertEqual(decision, "defer")
        self.assertEqual(state["lots"], [P1])
        self.assertEqual(state["until"] - state["since"], packet_defer.MAX_S)
        self.assertEqual(state["heads"], {str(P1): FROZEN})

    def test_gel_apres_avis_attend_aussi_un_verdict(self):
        self.assertEqual(self.decide(entry(causes=("freeze-after-verdict",)))[0], "defer")

    def test_hors_limites_aucun_report(self):
        cases = {
            "P2": entry(priority=2),
            "priorité absente": entry(priority=None),
            "gel de 10 min ou plus": entry(frozen_at=NOW - packet_defer.FRESH_S),
            "autre refus que l'avis": entry(causes=("verdicts-missing", "conflict")),
            "blocage": entry(causes=("blocked-verdict",)),
            "hold pilote": entry(causes=("pilot-hold",)),
            "gel qui n'est pas la tête publiée": entry(declared="e" * 40),
            "lot déjà prêt": entry(ready=True, causes=()),
            "lecture en erreur": entry(error="porte illisible"),
            "gel sans date": entry(frozen_at=None),
        }
        for label, item in cases.items():
            with self.subTest(label):
                self.assertEqual(self.decide(item), ("compose", {}))

    def test_un_tic_dans_la_fenetre_attend_encore(self):
        _, state = self.decide(entry())
        decision, kept = self.decide(entry(), data=state, now=NOW + 120)
        self.assertEqual(decision, "wait")
        self.assertEqual(kept["until"], state["until"])

    def test_borne_atteinte_compose_meme_sans_verdict(self):
        _, state = self.decide(entry())
        # le tic régulier suivant (600 s, à la gigue près) compose toujours
        for later in (packet_defer.MAX_S - packet_defer.MARGIN_S, packet_defer.MAX_S,
                      packet_defer.MAX_S + 300):
            with self.subTest(later):
                decision, kept = self.decide(entry(), data=state, now=NOW + later)
                self.assertEqual(decision, "compose")
                self.assertEqual(kept["waiting"], [P1])

    def test_verdict_rendu_compose_avant_la_borne(self):
        _, state = self.decide(entry())
        decision, kept = self.decide(entry(ready=True, causes=()), data=state,
                                     now=NOW + 60)
        self.assertEqual(decision, "compose")
        self.assertEqual(kept["waiting"], [])

    def test_pas_de_second_report_dans_la_meme_coupure(self):
        _, state = self.decide(entry())
        other = entry(9746, frozen_at=NOW + 500)
        # un autre P1 gelé pendant le report : ni prolongation ni second report
        self.assertEqual(self.decide(entry(ready=True, causes=()), other, data=state,
                                     now=NOW + 540)[0], "compose")
        self.assertEqual(self.decide(other, data=state, now=NOW + 700)[0], "compose")

    def test_un_porteur_cree_apres_le_report_ouvre_une_nouvelle_coupure(self):
        _, state = self.decide(entry())
        later = NOW + 3600
        decision, fresh = self.decide(entry(9746, frozen_at=later - 60), data=state,
                                      now=later, last=NOW + 610)
        self.assertEqual(decision, "defer")
        self.assertEqual(fresh["lots"], [9746])

    def test_un_report_anterieur_au_dernier_porteur_ne_compte_plus(self):
        _, state = self.decide(entry())
        self.assertIsNone(packet_defer.current(state, state["since"]))
        self.assertIs(packet_defer.current(state, state["since"] - 1), state)


class RecordTest(unittest.TestCase):
    def test_ecrit_et_relit_au_journal_partage(self):
        written = []

        class Events:
            def record(self, kind, obj, project, data):
                written.append((kind, obj, project, dict(data)))
                return 77

            def recent_type(self, kind, since, limit, *, object):
                return [{"id": 77, "data": written[-1][3]}] if written else []

        store = mock.Mock(events=Events())
        _, state = packet_defer.decide(None, payload(entry()), now=NOW, last_carrier_ts=0)
        with mock.patch.object(packet_defer.storage, "of", return_value=store):
            self.assertIsNone(packet_defer.latest(None, project="ameesh", target="main"))
            packet_defer.record(None, project="ameesh", target="main", state=state,
                                by="mesh-design")
            read = packet_defer.latest(None, project="ameesh", target="main")
        kind, obj, project, data = written[0]
        self.assertEqual((kind, obj, project),
                         ("packet.defer", "paquet-horaire:ameesh:main", "ameesh"))
        self.assertEqual(data["lots"], [P1])
        self.assertEqual(read["event"], 77)
        self.assertEqual(read["until"], state["until"])


class TickTest(Base):
    """Le report joué par le tic, avec le journal partagé simulé."""

    def setUp(self):
        super().setUp()
        self.shell.items[4000] = ph_carrier()
        self.shell.items[P1] = {"id": P1, "events": []}
        self.events: list[dict] = []
        self.ctx.defer_of = lambda: self.events[-1] if self.events else None
        self.ctx.defer_record = self.events.append
        self.ctx.candidates_cache = payload(entry())

    def at(self, now, *, items=None):
        self.ctx.now = now
        if items is not None:
            self.ctx.candidates_cache = payload(*items)
        return ph.tick(self.ctx)

    def test_report_ecrit_note_et_aucun_porteur(self):
        out = self.at(NOW)
        self.assertIn("composition reportée", out)
        self.assertEqual(self.shell.ran("work", "add"), [])
        self.assertEqual(len(self.events), 1)
        notes = [ev["note"] for ev in self.shell.items[P1]["events"]]
        self.assertEqual(len(notes), 1)
        self.assertIn("P1 #%d" % P1, notes[0])
        self.assertIn(FROZEN[:12], notes[0])

    def test_tic_suivant_compose_sans_second_report(self):
        self.at(NOW)
        out = self.at(NOW + 600)
        self.assertTrue(self.shell.ran("work", "add"))
        self.assertEqual(len(self.events), 1)
        self.assertTrue(any("aucun second report" in line for line in self.ctx.log))
        self.assertIn("ci-full demandée", out)

    def test_tic_hors_cadence_dans_la_fenetre_attend(self):
        self.at(NOW)
        self.assertIn("en attente de #%d" % P1, self.at(NOW + 120))
        self.assertEqual(self.shell.ran("work", "add"), [])
        self.assertEqual(len(self.events), 1)

    def test_p2_compose_sans_report(self):
        self.at(NOW, items=[entry(priority=2)])
        self.assertTrue(self.shell.ran("work", "add"))
        self.assertEqual(self.events, [])

    def test_journal_illisible_compose(self):
        def broken():
            raise RuntimeError("base injoignable")
        self.ctx.defer_of = broken
        self.at(NOW)
        self.assertTrue(self.shell.ran("work", "add"))
        self.assertEqual(self.events, [])

    def test_ecriture_refusee_compose(self):
        def refused(state):
            raise RuntimeError("écriture refusée")
        self.ctx.defer_record = refused
        self.at(NOW)
        self.assertTrue(self.shell.ran("work", "add"))

    def test_essai_n_ecrit_rien(self):
        self.ctx.dry_run = True
        self.assertIn("[essai] composition reportée", self.at(NOW))
        self.assertEqual(self.events, [])
        self.assertEqual(self.shell.items[P1]["events"], [])


def ph_carrier():
    from .test_3845_paquet_horaire import carrier
    return carrier()


if __name__ == "__main__":
    unittest.main()
