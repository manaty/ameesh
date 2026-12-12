# SPDX-License-Identifier: AGPL-3.0-only
"""#10245 — le contrat public expose la lisibilité d'un corps de courrier.

``ameesh.public.mail.unreadable_reason`` applique la règle du fil
(``ameesh.fil.unreadable_reason``) avant le dépôt : même raison pour les mêmes
corps, entrée bornée par ``MAX_BODY_BYTES``, aucune recopie du corps. Le
prédicat reste consultatif ; ``submit`` garde son refus à l'autorité du dépôt.
"""
from __future__ import annotations

import unittest

from ameesh import fil, registry
from ameesh.public import mail as public_mail
from ameesh.public.mail import InvalidSubmission, Submission

from .support import PgTestCase

#: un base64 d'un seul tenant (244 caractères) et un hexadécimal (270)
_B64 = "QUJD" * 60 + "ZA=="
_HEX = "deadbeef0123456789" * 15
_B64_FOLDED = "\n".join(_B64[i:i + 76] for i in range(0, len(_B64), 76))
_HEX_FOLDED = "\n".join(_HEX[i:i + 64] for i in range(0, len(_HEX), 64))


def unreadable_bodies() -> dict[str, str]:
    """Les corps que le cœur refuse, par catégorie du contrat."""
    return {
        "empty": "",
        "whitespace": "   \n\t",
        "control": "abc\x00def",
        "terminal-colour": "\x1b[31mrouge\x1b[0m",
        "lone-surrogate": "bin\udc80aire",
        "json-object": '{"a": 1}',
        "json-list": "[1, 2, 3]",
        "json-indented": '  {"a": {"b": [1]}}\n',
        "base64": _B64,
        "base64-folded": _B64_FOLDED,
        "hexadecimal": _HEX,
        "hexadecimal-folded": _HEX_FOLDED,
        "encoded-inside-text": "voici la pièce : " + _B64 + " merci",
    }


def readable_bodies() -> dict[str, str]:
    """Les corps lisibles, dont un texte long et un JSON qui n'est pas un objet."""
    limit = public_mail.MAX_BODY_BYTES
    return {
        "plain": "hello",
        "sentence": "Le lot est prêt : les tests ciblés passent sur les deux pilotes.",
        "multiline": "ligne 1\r\nligne 2\n\tindentée",
        "unicode": "réveille-toi 🚀 — Привет — 测试通过",
        "json-string": '"une chaîne JSON"',
        "not-json": "{pas du json}",
        "sha": "sha a3f5c9e1d2b4f6a8c0e1d3b5f7a9c1e3d5b7f9a1 vérifié",
        "long-readable": "mot " * (limit // 4),
        "padded": " " * 4096 + "hello" + "\n" * 4096,
    }


class ReadabilityPredicateTest(unittest.TestCase):
    """Le prédicat public, sans base : pureté, raisons du cœur et borne."""

    def test_the_predicate_matches_the_core_on_the_same_bodies(self):
        # ``submit`` trims edge whitespace before applying the rule; the
        # predicate mirrors that normalization (B of the #10245 review).
        for name, body in unreadable_bodies().items():
            with self.subTest(name):
                reason = public_mail.unreadable_reason(body)
                self.assertIsNotNone(reason)
                self.assertEqual(reason, fil.unreadable_reason(body.strip()))
        for name, body in readable_bodies().items():
            with self.subTest(name):
                self.assertIsNone(public_mail.unreadable_reason(body))
                self.assertIsNone(fil.unreadable_reason(body.strip()))

    def test_edge_cc_whitespace_is_trimmed_like_a_submission(self):
        # U+000B/000C/001C-001F are control characters that ``str.strip``
        # removes; ``submit`` accepts them at the edge, so the predicate must
        # not report them (B of the #10245 review).
        for code in ("\x0b", "\x0c", "\x1c", "\x1f"):
            with self.subTest(code=repr(code)):
                body = "hello" + code
                self.assertIsNone(public_mail.unreadable_reason(body))
                self.assertIsNone(fil.unreadable_reason(body.strip()))
                self.assertIsNotNone(fil.unreadable_reason(body))

    def test_the_predicate_is_pure_and_never_echoes_the_body(self):
        self.assertIn("unreadable_reason", public_mail.__all__)
        self.assertTrue(callable(public_mail.unreadable_reason))
        for name, body in unreadable_bodies().items():
            with self.subTest(name):
                first = public_mail.unreadable_reason(body)
                self.assertEqual(first, public_mail.unreadable_reason(body))
                if body:
                    self.assertNotIn(body, first)
        # un secret présent dans le corps n'apparaît jamais dans la raison
        secret = "SECRET-TOKEN-4f2a"
        reason = public_mail.unreadable_reason(secret + " " + _B64)
        self.assertIsNotNone(reason)
        self.assertIn("encoded", reason)
        self.assertNotIn(secret, reason)

    def test_the_input_is_bounded_by_max_body_bytes(self):
        limit = public_mail.MAX_BODY_BYTES
        self.assertIsNone(public_mail.unreadable_reason("mot " * (limit // 4)))
        over = "a" * (limit + 1)
        self.assertEqual(public_mail.unreadable_reason(over),
                         "body is larger than %d bytes" % limit)
        self.assertNotIn(over, public_mail.unreadable_reason(over))
        # les caractères tiennent sous la borne mais leur UTF-8 la dépasse
        multibyte = "é" * (limit // 2 + 1)
        self.assertLessEqual(len(multibyte), limit)
        self.assertEqual(public_mail.unreadable_reason(multibyte),
                         "body is larger than %d bytes" % limit)
        # le dépôt retire les blancs de bord avant de mesurer : le prédicat aussi
        self.assertIsNone(public_mail.unreadable_reason(
            " " * 4096 + "hello" + " " * 4096))

    def test_a_non_string_is_not_a_readable_body(self):
        for value in (None, b"hello", 42, ["hello"]):
            with self.subTest(value=value):
                self.assertEqual(public_mail.unreadable_reason(value),
                                 "body must be a string")


class SubmitAuthorityTest(PgTestCase):
    """Le prédicat est consultatif : ``submit`` refuse toujours les mêmes corps."""

    def setUp(self) -> None:
        super().setUp()
        for name in ("alpha", "beta"):
            registry.upsert(self.db, name, harness="codex", host=self.cfg.host)

    def submit(self, body: str):
        return public_mail.submit(
            self.db, "alpha", Submission(recipient="beta", body=body))

    def test_submit_still_refuses_every_unreadable_body(self):
        motifs = {
            "empty": "empty",
            "control": "control",
            "json-object": "JSON",
            "base64": "encoded",
            "hexadecimal-folded": "encoded",
        }
        for name, motif in motifs.items():
            body = unreadable_bodies()[name]
            with self.subTest(name):
                self.assertIsNotNone(public_mail.unreadable_reason(body))
                with self.assertRaises(InvalidSubmission) as caught:
                    self.submit(body)
                self.assertIn(motif, str(caught.exception))
        oversized = "a" * (public_mail.MAX_BODY_BYTES + 1)
        with self.assertRaises(InvalidSubmission) as caught:
            self.submit(oversized)
        self.assertIn("larger than", str(caught.exception))

    def test_submit_accepts_the_readable_bodies(self):
        for name, body in readable_bodies().items():
            with self.subTest(name):
                self.assertIsNone(public_mail.unreadable_reason(body))
                receipt = self.submit(body)
                self.assertGreater(receipt.id, 0)

    def test_submit_accepts_the_edge_trimmed_body_the_predicate_passes(self):
        for code in ("\x0b", "\x0c", "\x1c", "\x1f"):
            with self.subTest(code=repr(code)):
                body = "hello" + code
                self.assertIsNone(public_mail.unreadable_reason(body))
                self.assertGreater(self.submit(body).id, 0)
