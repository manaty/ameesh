# SPDX-License-Identifier: AGPL-3.0-only
"""#11665 (A1 « voir » de #11664) : décisions de l'owner publiées chiffrées.

Aucun envoi réel : le faux hub de #3536 sur la boucle locale, `POST
/mesh/alerts` avec `kind=decision` (contrat #11668). Les vecteurs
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
    ACCOUNT, RECIPIENT_PRIVATE, RECIPIENT_PUBLIC, SECRET, FakeMesh,
    requires_cryptography)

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

    def test_identites_stables(self):
        a = feed.alert_id(42, "pending")
        self.assertEqual(a, feed.alert_id(42, "pending"))
        self.assertNotEqual(a, feed.alert_id(42, "answered"))
        self.assertNotEqual(a, feed.alert_id(43, "pending"))
        self.assertEqual(feed.subject_id(42), feed.subject_id(42))
        self.assertNotEqual(feed.subject_id(42), feed.subject_id(43))
        self.assertNotIn(feed.subject_id(42), {feed.alert_id(42, s) for s in feed.STATES})
        uuid.UUID(a)
        self.assertEqual(a, a.lower())
        with self.assertRaises(ValueError):
            feed.alert_id(42, "bogus")

    def test_fenetre_des_closes(self):
        old = _view(1, state="answered", closed_ts=NOW - feed.CLOSED_WINDOW_S - 1)
        recent = _view(2, state="answered", closed_ts=NOW - 60)
        pending_old = _view(3, created_ts=NOW - 10 * feed.CLOSED_WINDOW_S)
        got = [(v["id"], s) for v, s in feed.events([old, recent, pending_old], NOW)]
        self.assertEqual(got, [(2, "answered"), (3, "pending")])


KEYS = {"account_id": ACCOUNT, "keys": [{"key_id": "wrap-1", "gen": 1,
                                         "public_key": RECIPIENT_PUBLIC}]}


def _aad(envelope):
    return nx.decision_content_aad(envelope["alert_id"], envelope["occurred_at"],
                                   envelope["subject_id"], envelope["state"])


def _open(envelope, aad=None):
    cek = nx.unwrap_from_x25519(RECIPIENT_PRIVATE, nx.WrapContext(ACCOUNT, 1),
                                base64.b64decode(envelope["wraps"][0]["wrap"]))
    return nx.open_content(cek, base64.b64decode(envelope["nonce"]),
                           base64.b64decode(envelope["ciphertext"]),
                           _aad(envelope) if aad is None else aad)


def _decrypt(envelope):
    return json.loads(_open(envelope))


@requires_cryptography
class EnvelopeTest(unittest.TestCase):
    def test_aad_longue_et_courte_refusee(self):
        env = feed.envelope(_view(7), "pending", KEYS, iso_utc=notify.iso_utc)
        self.assertEqual(_aad(env).decode(), "1|%s|%s|decision|%s|pending" % (
            env["alert_id"], env["occurred_at"], env["subject_id"]))
        self.assertEqual(_decrypt(env)["view"]["id"], 7)
        with self.assertRaises(Exception):
            _open(env, nx.content_aad(env["alert_id"], env["occurred_at"]))
        # l'AAD courte des autres alertes est inchangée
        self.assertEqual(nx.content_aad("x", "t"), b"1|x|t")

    def test_contenu_repete_kind_sujet_etat(self):
        env = feed.envelope(_view(8, urgent=True, due_ts=NOW + 60), "pending", KEYS,
                            iso_utc=notify.iso_utc)
        plain = _decrypt(env)
        self.assertEqual((plain["kind"], plain["subject_id"], plain["state"]),
                         ("decision", env["subject_id"], "pending"))
        self.assertEqual(plain["due_ts"], NOW + 60)
        self.assertEqual(env["severity"], "urgent")

    def test_trop_grand_jamais_coupe(self):
        big = _view(9, question="x" * (feed.MAX_CIPHERTEXT_B64 + 10), due_ts=NOW + 5)
        env = feed.envelope(big, "pending", KEYS, iso_utc=notify.iso_utc)
        self.assertLessEqual(len(env["ciphertext"]), feed.MAX_CIPHERTEXT_B64)
        plain = _decrypt(env)
        self.assertEqual(plain, {"kind": "decision", "subject_id": env["subject_id"],
                                 "state": "pending", "too_large": True, "id": 9,
                                 "requester": "mesh-design", "lot": 11665,
                                 "due_ts": NOW + 5})

    def test_sans_cle_pas_d_enveloppe(self):
        self.assertIsNone(feed.envelope(_view(10), "pending",
                                        {"account_id": ACCOUNT, "keys": []},
                                        iso_utc=notify.iso_utc))

    def test_enveloppe_exemple_du_contrat(self):
        built = build_sample()
        if os.environ.get("AMEESH_REGEN_DECISION_VECTORS") == "1":
            with open(SAMPLE, "w", encoding="utf-8") as fh:
                json.dump(built, fh, ensure_ascii=False, indent=2, sort_keys=True)
                fh.write("\n")
        with open(SAMPLE, encoding="utf-8") as fh:
            stored = json.load(fh)
        self.assertEqual(stored, built)
        plain = _decrypt(stored["envelope"])
        self.assertEqual(plain, stored["plaintext"])


SAMPLE = os.path.join(os.path.dirname(__file__), "fixtures",
                      "decision-envelope-sample.json")


def build_sample(life=0) -> dict:
    """Une enveloppe chiffrée déterministe (clé de test publique), contrat
    commun avec l'appli Nexlink : clé privée du destinataire, CEK et nonces
    fixés — jamais une clé réelle."""
    view = _view(4242, question="Allumer le canal mesh-alerts en staging ? « oui » 🚀",
                 due_ts=NOW + 86400.0, urgent=True)
    if life:
        view["proof_reopen_count"] = life
    env = feed.envelope(view, "pending", KEYS, iso_utc=notify.iso_utc,
                        cek=bytes(range(100, 132)), nonce=bytes(range(12)),
                        ephemeral_private=bytes(range(50, 82)),
                        wrap_nonce=bytes(range(20, 32)))
    return {"schema": "ameesh-decision-envelope-sample/1",
            "source": "#11665 / #11668 : test key only, never a real key",
            "recipient": {"account_id": ACCOUNT, "gen": 1,
                          "private_key_hex": RECIPIENT_PRIVATE.hex(),
                          "public_key_hex": KEYS["keys"][0]["public_key"].hex()},
            "aad": _aad(env).decode("utf-8"),
            "plaintext": feed.content(view, "pending"),
            "envelope": env}


class FeedMesh(FakeMesh):
    """Le faux hub de #3536 : sur `POST /mesh/alerts`, la première enveloppe
    acceptée par `alert_id` gagne (comme le hub #11668)."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.stored: dict = {}
        handler = self.server.RequestHandlerClass
        owner = self

        def do_post(inner):
            inner._record()
            request = owner.requests[-1]
            if inner.path != "/mesh/alerts":
                inner._json(404, {"error": "not_found"})
                return
            body = json.loads(request["body"])
            key = request["headers"].get("X-Mesh-Idempotency-Key")
            duplicate = body["alert_id"] in owner.stored
            owner.stored.setdefault(body["alert_id"], body)
            if owner.responses:
                status, payload = owner.responses.pop(0)
            else:
                status, payload = 202, {"accepted": True, "duplicate": duplicate,
                                        "id": key}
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
        return self.server.by_path("/mesh/alerts", "POST")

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
            self.assertEqual(set(body), {"v", "alert_id", "severity", "occurred_at",
                                         "kind", "subject_id", "state", "ciphertext",
                                         "nonce", "wraps"})
            self.assertEqual(body["kind"], "decision")
            self.assertEqual(body["subject_id"], feed.subject_id(view["id"]))
            # hors des champs opaques (base64), aucun contenu de la décision
            raw = json.dumps({k: v for k, v in body.items()
                              if k not in ("ciphertext", "nonce", "wraps")},
                             ensure_ascii=False)
            for secret in (view["question"], "mesh-design", "11665", "titre du lot",
                           str(view["id"])):
                self.assertNotIn(secret, raw)
            self.assertEqual(post["headers"]["X-Mesh-Idempotency-Key"], body["alert_id"])
            plain = _decrypt(body)
            self.assertEqual(plain["view"]["question"], view["question"])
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
        self.assertEqual(first["alert_id"], second["alert_id"])
        self.assertEqual(first["occurred_at"], second["occurred_at"])
        self.assertEqual(len(self.server.stored), 1)
        # changement d'état : nouvelle enveloppe, même sujet
        nx_notify.publish_decisions(self.sender, self.channel,
                                    [_view(201, state="answered", closed_ts=NOW + 90)],
                                    ledger, NOW + 120)
        self.assertEqual(len(self.server.stored), 2)
        self.assertEqual({e["subject_id"] for e in self.server.stored.values()},
                         {feed.subject_id(201)})

    @requires_cryptography
    def test_sans_cle_puis_cle_publie_chiffre(self):
        # relecture #11665 : sans clé, rien n'est envoyé ni marqué ; la clé
        # venue, la MÊME identité part chiffrée et c'est elle que le hub garde
        self.server.keys = []
        ledger = {}
        with self.assertRaises(notify.ChannelError):
            nx_notify.publish_decisions(self.sender, self.channel,
                                        [_view(401, question="Privé")], ledger, NOW)
        self.assertEqual(self.posts(), [])
        self.assertEqual(ledger, {})
        self.server.keys = [{"key_id": "wrap-1", "gen": 1, "alg": nx.KEY_ALG,
                             "public_key": KEYS["keys"][0]["public_key"].hex(),
                             "active": True}]
        self.sender.channel_state.clear()   # cache des clés expiré
        self.assertEqual(nx_notify.publish_decisions(
            self.sender, self.channel, [_view(401, question="Privé")], ledger,
            NOW + 60), 1)
        (stored,) = self.server.stored.values()
        self.assertNotIn("content_free", stored)
        self.assertEqual(_decrypt(stored)["view"]["question"], "Privé")

    @requires_cryptography
    def test_reopen_creates_new_subject_and_each_life_is_idempotent(self):
        ledger = {}
        pending = _view(601)
        answered = _view(601, state="answered", closed_ts=NOW + 1)
        reopened = _view(601, proof_reopen_count=1)
        for view in (pending, answered, reopened):
            self.assertEqual(nx_notify.publish_decisions(
                self.sender, self.channel, [view], ledger, NOW + 2), 1)
            self.assertEqual(nx_notify.publish_decisions(
                self.sender, self.channel, [view], ledger, NOW + 2), 0)
        posts = [json.loads(p["body"]) for p in self.posts()]
        self.assertEqual(posts[0]["subject_id"], posts[1]["subject_id"])
        self.assertNotEqual(posts[0]["subject_id"], posts[2]["subject_id"])
        self.assertNotEqual(posts[0]["alert_id"], posts[2]["alert_id"])
        self.assertEqual(posts[2]["subject_id"], feed.subject_id(601, 1))
        self.assertEqual(nx_notify.publish_decisions(
            self.sender, self.channel, [reopened], {}, NOW + 2), 1)
        self.assertEqual(len(self.server.stored), 3)

    @requires_cryptography
    def test_final_absorbs_stale_pending_in_same_life(self):
        ledger = {}
        answered = _view(602, state="answered", closed_ts=NOW)
        self.assertEqual(nx_notify.publish_decisions(
            self.sender, self.channel, [answered], ledger, NOW), 1)
        self.assertEqual(nx_notify.publish_decisions(
            self.sender, self.channel, [_view(602)], ledger, NOW), 0)

    @requires_cryptography
    def test_fixture_reopened(self):
        path = os.path.join(os.path.dirname(__file__), "fixtures",
                            "decision-envelope-r1-sample.json")
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), build_sample(1))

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
