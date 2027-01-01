# SPDX-License-Identifier: AGPL-3.0-only
"""#11665 (A1 « voir » de #11664) : décisions de l'owner publiées chiffrées.

Aucun envoi réel : le faux hub de #3536 sur la boucle locale, route
``POST /mesh/decisions`` ajoutée. Les vecteurs
``tests/fixtures/decision-answer-vectors.json`` sont le contrat de la
signature côté appli (N2) : ce test les régénère et compare au bit près
(``AMEESH_REGEN_DECISION_VECTORS=1`` les réécrit).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import types
import unittest
import uuid

from ameesh import decisions, notify
from ameesh.modules.nexlink import alerts as nx
from ameesh.modules.nexlink import decision_feed as feed
from ameesh.modules.nexlink import notify as nx_notify

from tests.test_3536_notify_nexlink import (  # noqa: E402
    ACCOUNT, RECIPIENT_PRIVATE, SECRET, FakeMesh, requires_cryptography)

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures",
                       "decision-answer-vectors.json")
NOW = 1798761600.0  # 2027-01-01T00:00:00Z


def _view(ident=4242, **over):
    base = {"schema": decisions.SCHEMA, "id": ident, "state": "pending",
            "project": "ameesh", "lot": 11665, "lot_title": "titre du lot",
            "requester": "mesh-design", "owner": "human:owner",
            "question": "Allumer le canal ?",
            "options": [{"key": "a", "label": "oui"}, {"key": "b", "label": "non"}],
            "recommend": "a", "why": "parce que", "urgent": False,
            "needs_signature": True, "supersedes": None, "supersedes_option": None,
            "superseded_by": None, "due_ts": None, "created_ts": NOW - 3600.0,
            "closed_ts": None, "answer": None, "withdrawn": None,
            "repair_plan": None}
    base.update(over)
    return base


def _cases():
    """Les cas du contrat : (nom, vue complète, texte, option, humain)."""
    return [
        ("simple", _view(1), "a", "a", "human:owner"),
        ("accents", _view(2, question="Déployer l'été à Genève ? « çà »",
                          options=[{"key": "a", "label": "Oui, déjà prêt"},
                                   {"key": "b", "label": "Non — après Noël"}]),
         "a", "a", "human:owner"),
        ("emoji", _view(3, question="Go prod 🚀 ?",
                        options=[{"key": "a", "label": "✅ oui"},
                                 {"key": "b", "label": "❌ non 🙅"}]),
         "b", "b", "human:owner"),
        ("guillemets", _view(4, question='Texte "cité" et \'apostrophe\' \\ barre',
                             options=[{"key": "a", "label": 'dire "oui"'}]),
         'a', "a", "human:owner"),
        ("options_vides", _view(5, options=[]), "faites au mieux", None,
         "human:owner"),
        ("reponse_libre", _view(6), "ni a ni b :\nattendre lundi\ttab", None,
         "human:owner"),
        ("supersedes", _view(7, supersedes=6, supersedes_option="a"),
         "a", "a", "human:owner"),
        ("repair_plan", _view(8, repair_plan={"key": "plan-11665", "digest": "ab" * 32,
                                              "steps": ["ignoré par la signature"]}),
         "a", "a", "human:owner"),
        ("checksum_fields", _view(9, options=[
            {"key": "a", "label": "appliquer",
             "approved_checksums": ["0123456789abcdef" * 4]},
            {"key": "b", "label": "refuser"}], sha256="fe" * 32),
         "a", "a", "human:owner"),
        ("lot_texte_sans_lot", _view(10, lot=None, requester="pilote-ameesh",
                                     created_ts=NOW - 0.25),
         "b", "b", "human:owner"),
        ("cjk_et_nul", _view(11, question="決定 ? \u0000 fin",
                             options=[{"key": "x", "label": "是"}]),
         "x", "x", "human:owner"),
    ]


def build_vectors() -> dict:
    vectors = []
    for name, view, text, option, human in _cases():
        signing = feed.signing_view(view)
        document = decisions.answer_document(signing, text, option, human)
        canonical = json.dumps(document, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=False)
        vectors.append({"name": name, "view": signing,
                        "choice": {"text": text, "option": option, "by": human},
                        "document": canonical,
                        "sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest()})
    return {"schema": "ameesh-decision-answer-vectors/1",
            "source": "#11665; decisions.answer_document, json.dumps(sort_keys=True, "
                      "separators=(',', ':'), ensure_ascii=False), sha256 of UTF-8",
            "vectors": vectors}


class VectorsTest(unittest.TestCase):
    def test_vecteurs_regeneres_identiques(self):
        built = build_vectors()
        if os.environ.get("AMEESH_REGEN_DECISION_VECTORS") == "1":
            with open(FIXTURE, "w", encoding="utf-8") as fh:
                json.dump(built, fh, ensure_ascii=False, indent=2, sort_keys=True)
                fh.write("\n")
        with open(FIXTURE, encoding="utf-8") as fh:
            stored = json.load(fh)
        self.assertEqual(stored, built)
        self.assertGreaterEqual(len(stored["vectors"]), 10)

    def test_vecteurs_egaux_a_la_signature_du_coeur(self):
        # la vue publiée (sous-ensemble) signe exactement comme la vue complète
        for name, view, text, option, human in _cases():
            with self.subTest(name):
                self.assertEqual(
                    decisions.answer_digest(feed.signing_view(view), text, option, human),
                    decisions.answer_digest(view, text, option, human))

    def test_vecteur_digest_du_fichier(self):
        with open(FIXTURE, encoding="utf-8") as fh:
            stored = json.load(fh)
        for vector in stored["vectors"]:
            with self.subTest(vector["name"]):
                choice = vector["choice"]
                self.assertEqual(
                    vector["sha256"],
                    decisions.answer_digest(vector["view"], choice["text"],
                                            choice["option"], choice["by"]))


class StateTest(unittest.TestCase):
    def test_etats(self):
        self.assertEqual(feed.feed_state(_view(), NOW), "pending")
        self.assertEqual(feed.feed_state(_view(due_ts=NOW - 1), NOW), "expired")
        self.assertEqual(feed.feed_state(_view(state="answered"), NOW), "answered")
        self.assertEqual(feed.feed_state(_view(state="answered", superseded_by=9), NOW),
                         "superseded")
        self.assertEqual(feed.feed_state(_view(state="withdrawn",
                                               withdrawn={"replaced_by": 9}), NOW),
                         "superseded")
        self.assertEqual(feed.feed_state(_view(state="withdrawn", withdrawn={}), NOW),
                         "withdrawn")
        self.assertEqual(feed.feed_state(_view(state="closed"), NOW), "withdrawn")
        self.assertIsNone(feed.feed_state(_view(state="qa"), NOW))

    def test_identite_stable_par_decision_et_etat(self):
        a = feed.envelope_id(42, "pending")
        self.assertEqual(a, feed.envelope_id(42, "pending"))
        self.assertNotEqual(a, feed.envelope_id(42, "answered"))
        self.assertNotEqual(a, feed.envelope_id(43, "pending"))
        uuid.UUID(a)
        with self.assertRaises(ValueError):
            feed.envelope_id(42, "bogus")

    def test_fenetre_des_closes(self):
        old = _view(1, state="answered", closed_ts=NOW - feed.CLOSED_WINDOW_S - 1)
        recent = _view(2, state="answered", closed_ts=NOW - 60)
        pending_old = _view(3, created_ts=NOW - 10 * feed.CLOSED_WINDOW_S)
        got = [(v["id"], s) for v, s in feed.events([old, recent, pending_old], NOW)]
        self.assertEqual(got, [(2, "answered"), (3, "pending")])


def _decrypt(envelope):
    cek = None
    for wrap in envelope["wraps"]:
        cek = nx.unwrap_from_x25519(RECIPIENT_PRIVATE, nx.WrapContext(ACCOUNT, 1),
                                    base64.b64decode(wrap["wrap"]))
    aad = feed.content_aad(envelope["envelope_id"], envelope["occurred_at"],
                           envelope["state"])
    return json.loads(nx.open_content(cek, base64.b64decode(envelope["nonce"]),
                                      base64.b64decode(envelope["ciphertext"]), aad))


class FeedMesh(FakeMesh):
    """Le faux hub de #3536, plus la route des décisions (dédup par clé)."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.stored: dict = {}
        handler = self.server.RequestHandlerClass
        owner = self
        original = handler.do_POST

        def do_post(inner):
            if inner.path != feed.FEED_PATH:
                return original(inner)
            inner._record()
            request = owner.requests[-1]
            key = request["headers"].get("X-Mesh-Idempotency-Key")
            duplicate = key in owner.stored
            owner.stored.setdefault(key, json.loads(request["body"]))
            if owner.responses:
                status, payload = owner.responses.pop(0)
            else:
                status, payload = 202, {"accepted": True, "duplicate": duplicate}
            inner._json(status, payload)

        handler.do_POST = do_post


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.server = FeedMesh()
        self.addCleanup(self.server.close)
        ncfg = notify.parse_config({
            "routes": {"human:owner": ["nx"]},
            "channels": {"nx": {"type": "nexlink", "url": self.server.url,
                                "token_env": "MESH_SECRET", "decisions": True}}})
        self.channel = ncfg.channels["nx"]
        self.sender = notify.Sender(env={"MESH_SECRET": SECRET})

    def posts(self):
        return self.server.by_path(feed.FEED_PATH, "POST")

    @requires_cryptography
    def test_emission_par_etat_et_contenu_jamais_en_clair(self):
        views = [
            _view(101, question="Secret très privé « alpha »"),
            _view(102, question="Échue", due_ts=NOW - 5),
            _view(103, question="Répondue", state="answered", closed_ts=NOW - 30),
            _view(104, question="Retirée", state="withdrawn", closed_ts=NOW - 20,
                  withdrawn={"by": "mesh-design", "why": "plus utile"}),
            _view(105, question="Remplacée", state="withdrawn", closed_ts=NOW - 10,
                  withdrawn={"by": "mesh-design", "replaced_by": 106}),
        ]
        ledger = {}
        sent = nx_notify.publish_decisions(self.sender, self.channel, views, ledger, NOW)
        self.assertEqual(sent, 5)
        posts = self.posts()
        self.assertTrue(all(p["signature_ok"] for p in posts))
        states = {}
        for post, view in zip(posts, views):
            body = json.loads(post["body"])
            self.assertEqual(set(body) - {"ciphertext", "nonce", "wraps"},
                             {"v", "type", "envelope_id", "state", "occurred_at"})
            self.assertEqual(body["type"], "decision")
            # hors des champs opaques (base64), aucun contenu de la décision
            raw = json.dumps({k: v for k, v in body.items()
                              if k not in ("ciphertext", "nonce", "wraps")},
                             ensure_ascii=False)
            for secret in (view["question"], "mesh-design", "11665", "titre du lot",
                           str(view["id"])):
                self.assertNotIn(secret, raw)
            self.assertEqual(post["headers"]["X-Mesh-Idempotency-Key"],
                             body["envelope_id"])
            plain = _decrypt(body)
            self.assertEqual(plain["view"]["question"], view["question"])
            self.assertEqual(plain["view"]["id"], view["id"])
            self.assertEqual(plain["state"], body["state"])
            states[view["id"]] = body["state"]
        self.assertEqual(states, {101: "pending", 102: "expired", 103: "answered",
                                  104: "withdrawn", 105: "superseded"})
        self.assertEqual(_decrypt(json.loads(posts[4]["body"]))["replaced_by"], 106)

    @requires_cryptography
    def test_idempotence_registre_et_reemission_apres_panne(self):
        views = [_view(201)]
        ledger = {}
        nx_notify.publish_decisions(self.sender, self.channel, views, ledger, NOW)
        self.assertEqual(nx_notify.publish_decisions(
            self.sender, self.channel, views, ledger, NOW + 30), 0)
        self.assertEqual(len(self.posts()), 1)
        # registre perdu (panne) : même identité, même instant, le hub déduplique
        nx_notify.publish_decisions(self.sender, self.channel, views, {}, NOW + 60)
        first, second = (json.loads(p["body"]) for p in self.posts())
        self.assertEqual(first["envelope_id"], second["envelope_id"])
        self.assertEqual(first["occurred_at"], second["occurred_at"])
        self.assertEqual(len(self.server.stored), 1)
        # changement d'état : nouvelle enveloppe
        nx_notify.publish_decisions(self.sender, self.channel,
                                    [_view(201, state="answered", closed_ts=NOW + 90)],
                                    ledger, NOW + 120)
        self.assertEqual(len(self.server.stored), 2)

    @requires_cryptography
    def test_echec_rien_marque(self):
        self.server.responses = [(503, {"error": "down"})]
        ledger = {}
        with self.assertRaises(notify.ChannelError):
            nx_notify.publish_decisions(self.sender, self.channel, [_view(301)],
                                        ledger, NOW)
        self.assertEqual(ledger, {})

    def test_desactive_par_defaut(self):
        ncfg = notify.parse_config({
            "routes": {"human:owner": ["nx"]},
            "channels": {"nx": {"type": "nexlink", "url": self.server.url,
                                "token_env": "MESH_SECRET"}}})
        self.assertEqual(nx_notify.publish_decisions(
            self.sender, ncfg.channels["nx"], [_view(501)], {}, NOW), 0)
        self.assertEqual(self.server.requests, [])

    def test_sans_cle_content_free(self):
        self.server.keys = []
        nx_notify.publish_decisions(self.sender, self.channel,
                                    [_view(401, question="Privé")], {}, NOW)
        (post,) = self.posts()
        body = json.loads(post["body"])
        self.assertTrue(body["content_free"])
        self.assertNotIn("ciphertext", body)
        self.assertNotIn(b"Priv", post["body"])


class NotifierHookTest(unittest.TestCase):
    """La passe du notificateur publie les décisions de chaque owner."""

    def test_passe_publie_par_owner(self):
        calls = []
        fake = types.SimpleNamespace(
            publish_decisions=lambda sender, channel, views, ledger, now:
            calls.append((channel.name, [v["id"] for v in views])) or len(views))
        ncfg = notify.parse_config({
            "default_human": "human:owner",
            "routes": {"human:owner": ["d"], "human:autre": ["d2"]},
            "channels": {"d": {"type": "desktop"}, "d2": {"type": "desktop"}}})
        notifier = types.SimpleNamespace(
            ncfg=ncfg, dry_run=False, state={}, sender=notify.Sender(env={}),
            delivery_dirty=False, log=lambda text: None,
            _hold_tripped=lambda: False, _effects_open=lambda: True)
        views = [_view(1, owner=None), _view(2, owner="human:autre"),
                 _view(3, owner="human:owner")]
        orig = (decisions.pending, decisions.history, notify.channel_provider)
        try:
            decisions.pending = lambda db, now=None: views
            decisions.history = lambda db, now=None: []
            notify.channel_provider = lambda kind: fake
            notify.Notifier._decision_feed(notifier, object(), NOW)
        finally:
            decisions.pending, decisions.history, notify.channel_provider = orig
        self.assertEqual(sorted(calls), [("d", [1, 3]), ("d2", [2])])
        self.assertTrue(notifier.delivery_dirty)
        self.assertIn("decision_feed", notifier.state)

    def test_aucun_canal_allume_base_non_lue(self):
        fake = types.SimpleNamespace(publish_decisions=lambda *a: 1,
                                     decisions_enabled=lambda channel: False)
        ncfg = notify.parse_config({"routes": {"human:owner": ["d"]},
                                    "channels": {"d": {"type": "desktop"}}})
        notifier = types.SimpleNamespace(
            ncfg=ncfg, dry_run=False, state={}, sender=notify.Sender(env={}),
            delivery_dirty=False, log=lambda text: None,
            _hold_tripped=lambda: False, _effects_open=lambda: True)
        orig = (decisions.pending, notify.channel_provider)
        try:
            decisions.pending = lambda *a, **k: self.fail("base lue")
            notify.channel_provider = lambda kind: fake
            notify.Notifier._decision_feed(notifier, object(), NOW)
        finally:
            decisions.pending, notify.channel_provider = orig
        self.assertEqual(notifier.state, {})


if __name__ == "__main__":
    unittest.main()
