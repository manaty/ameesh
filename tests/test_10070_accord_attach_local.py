# SPDX-License-Identifier: AGPL-3.0-only
"""#10070 (manaty/ameesh#7305) : le « go » tapé par un humain dans SON attach
local vaut accord. Le journal A0 écrit `human:X` (et non `human:X@hôte`)
quand le canon prouve que l'hôte du bail est à X (`responsible` résolu) et que
`user@hôte` est l'un des `local_accounts` de X ; sinon le suffixe du bail reste,
et l'accord reste refusé. Le grant distant vérifié garde la priorité.
Postgres réel pour l'accord de bout en bout."""
from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

from ameesh import attach_journal as A, attach_session, canon, receipts

from .support import PgTestCase
from .test_7631_accord_cle_fichier import ALICE, AccordBase
from .webauthn_soft import make_request


def member(title, *accounts):
    return SimpleNamespace(title=title, local_accounts=list(accounts))


def host(title, responsible):
    return SimpleNamespace(title=title, responsible=responsible)


def a_canon(hosts, members, *, untrusted=False):
    sources = [SimpleNamespace(mode="untrusted" if untrusted else "git")]
    return canon.Canon(root="/unused", sources=sources, members=members, hosts=hosts)


def binding(owner):
    return SimpleNamespace(runner_id=owner)


class HumanAuthorTest(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.host = self.cfg.host
        self.local = "attach:alice@%s" % self.host
        env = mock.patch.dict("os.environ", {attach_session.ENV_HUMAN: ""})
        env.start()
        self.addCleanup(env.stop)

    def author(self, canons, owner=None):
        with mock.patch.object(canon, "load_configured", return_value=canons):
            return A.human_author(binding(owner or self.local), self.cfg)

    def owned(self, **kwargs):
        return a_canon([host(self.host, "human:alice")],
                       [member("alice", "alice@%s" % self.host)], **kwargs)

    def test_hote_et_compte_de_x(self):
        self.assertEqual(self.author([self.owned()]), ALICE)

    def test_autre_utilisateur_garde_le_suffixe(self):
        owner = "attach:bob@%s" % self.host
        self.assertEqual(self.author([self.owned()], owner), "human:bob@%s" % self.host)

    def test_compte_non_declare_garde_le_suffixe(self):
        c = a_canon([host(self.host, "human:alice")], [member("alice")])
        self.assertEqual(self.author([c]), "human:" + self.local[len("attach:"):])

    def test_hote_d_un_autre_humain(self):
        c = a_canon([host(self.host, "human:bob")],
                    [member("alice", "alice@%s" % self.host), member("bob")])
        self.assertEqual(self.author([c]), "human:alice@%s" % self.host)

    def test_hote_sans_owner_ou_non_resolu(self):
        for responsible in (None, "alice", "agent:alice", "human:inconnu"):
            with self.subTest(responsible):
                c = a_canon([host(self.host, responsible)],
                            [member("alice", "alice@%s" % self.host)])
                self.assertEqual(self.author([c]), "human:alice@%s" % self.host)

    def test_hote_non_declare(self):
        c = a_canon([host("ailleurs", "human:alice")],
                    [member("alice", "alice@%s" % self.host)])
        self.assertEqual(self.author([c]), "human:alice@%s" % self.host)

    def test_bail_d_un_autre_hote(self):
        other = "attach:alice@ailleurs"
        c = a_canon([host("ailleurs", "human:alice")], [member("alice", "alice@ailleurs")])
        self.assertEqual(self.author([c], other), "human:alice@ailleurs")

    def test_deux_canons_en_desaccord(self):
        other = a_canon([host(self.host, "human:bob")], [member("bob")])
        self.assertEqual(self.author([self.owned(), other]), "human:alice@%s" % self.host)

    def test_deux_canons_d_accord(self):
        silent = a_canon([host("ailleurs", "human:carol")], [member("carol")])
        self.assertEqual(self.author([self.owned(), self.owned(), silent]), ALICE)

    def test_canon_non_approuve(self):
        self.assertEqual(self.author([self.owned(untrusted=True)]),
                         "human:alice@%s" % self.host)

    def test_canon_illisible(self):
        with mock.patch.object(canon, "load_configured", side_effect=RuntimeError("x")):
            self.assertEqual(A.human_author(binding(self.local), self.cfg),
                             "human:alice@%s" % self.host)

    def test_grant_distant_prioritaire(self):
        with mock.patch.dict("os.environ", {attach_session.ENV_HUMAN: "human:bob"}):
            self.assertEqual(self.author([self.owned()]), "human:bob")

    def test_bail_distant_sans_grant(self):
        owner = "attach:tenant:device"
        self.assertEqual(self.author([self.owned()], owner), "human:tenant:device")


class AccordDeBoutEnBoutTest(AccordBase):
    """Le go du journal A0 d'un attach local passe `verify_receipt`."""

    def setUp(self) -> None:
        super().setUp()
        env = mock.patch.dict("os.environ", {attach_session.ENV_HUMAN: ""})
        env.start()
        self.addCleanup(env.stop)
        h = self.cfg.host
        self.canons = [a_canon([host(h, ALICE)], [member("alice", "alice@%s" % h)])]

    def receipt_from_attach(self, user):
        with mock.patch.object(canon, "load_configured", return_value=self.canons):
            author = A.human_author(binding("attach:%s@%s" % (user, self.cfg.host)),
                                    self.cfg)
        request = make_request(ALICE)
        request["accord"] = self.go(author=author, text="go %s" % request["action_id"])
        return self.key.receipt(request)

    def test_attach_local_de_l_owner_accepte(self):
        verdict = self.verify(self.receipt_from_attach("alice"))
        self.assertTrue(verdict.ok, verdict.reason)

    def test_attach_local_d_un_autre_refuse(self):
        self.assertRefused(self.verify(self.receipt_from_attach("bob")), receipts.ACCORD)
