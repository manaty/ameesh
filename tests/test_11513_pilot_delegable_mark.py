"""#11513: the project's pilot marks a free decision delegable to the §10 signer."""
import contextlib
import os
import types
import unittest
from unittest import mock

from ameesh import assignments, decisions, identity, lot_class, pilot_gesture, registry, storage, work


PILOT = identity.Binding(name="pilote", source="runner", runner_id="r1", epoch=7, ok=True)


class _Canon:
    """Minimal canon: owns the rows whose `canon` is `name`."""

    def __init__(self, name, cards):
        self.name, self.id = name, name
        self.readable = True
        self.agents = [
            types.SimpleNamespace(title=agent, roles=roles,
                                  fiche=types.SimpleNamespace(data={"roles": roles}))
            for agent, roles in cards.items()
        ]

    def owns(self, row_canon):
        return row_canon == self.name


class _Db:
    def transaction(self):
        return contextlib.nullcontext(self)


class _Events:
    def __init__(self):
        self.rows = []

    def record(self, type, object, project, data):
        self.rows.insert(0, {"id": len(self.rows) + 1, "type": type, "object": object,
                             "data": dict(data)})
        return len(self.rows)

    def recent_type(self, type, days, limit, object=None):
        return [r for r in self.rows if r["type"] == type and r["object"] == object][:limit]


DECLARATIONS = (
    "Accorder le programme ?\nprogramme/1 project=ameesh programme=p features=f grant=a "
    "until=2027-01-31T00:00:00Z",
    "Exception de relecture ?\nreview-exception/1 lot=10 sha=abc",
    "Sortie de provenance ?\nprovenance-exit/1 lot=10",
    "Mise en prod ? prod-go/1 project=ameesh",
    "Autre geste\nfuture-grant/2 lot=10",
)


OWNER_OPTIONS = (
    [{"key": "confirm-spend-12", "label": "confirmer"}, {"key": "b", "label": "non"}],
    [{"key": "publish", "label": "publier stable-channel:ameesh@manaty/ameesh"}],
    [{"key": "a", "label": "go stable-channel:ameesh@manaty/ameesh"}, {"key": "b", "label": "non"}],
    [{"key": "a", "label": "release-major:ameesh@3.0.0"}, {"key": "b", "label": "non"}],
    [{"key": "a", "label": "roadmap-verify:ameesh#4@abc"}, {"key": "b", "label": "non"}],
    [{"key": "a", "label": "roadmap-date:ameesh#2@abc"}, {"key": "b", "label": "non"}],
    [{"key": "a", "label": "oui", "approved_sha256": "0" * 64}, {"key": "b", "label": "non"}],
)


def _view(**over):
    view = {"id": 5, "state": "pending", "project": "ameesh", "lot": 10, "requester": "dev",
            "question": "Garder le seuil à 30 s ?", "recommend": "a", "created_ts": 100.0,
            "options": [{"key": "a", "label": "oui"}, {"key": "b", "label": "non"}],
            "category": None}
    view.update(over)
    return view


class _Fixture(unittest.TestCase):
    def setUp(self):
        self.events = _Events()
        self.item = {"id": 10, "app": "ameesh", "assignee": "dev"}
        self.view = _view()
        self.cls = {"class": "normal", "doubt": False}
        self.orchestrator = True
        self.fence = mock.Mock()
        patches = [
            mock.patch.object(storage, "is_remote", return_value=False),
            mock.patch.object(storage, "of", return_value=mock.Mock(events=self.events)),
            mock.patch.object(identity, "resolve_binding", side_effect=lambda *a, **k: self.binding),
            mock.patch.object(decisions, "get", side_effect=lambda *a, **k: self.view),
            mock.patch.object(work, "get", side_effect=lambda *a, **k: self.item),
            mock.patch.object(work, "note"),
            mock.patch.object(decisions, "delegated_signer_policy", return_value=("bureau", 272525)),
            mock.patch.object(assignments, "is_orchestrator", side_effect=lambda *a, **k: self.orchestrator),
            mock.patch.object(registry, "get", side_effect=lambda db, name: {
                "name": name, "projects": ["ameesh"]}),
            mock.patch.object(lot_class, "of_lot", side_effect=lambda *a, **k: self.cls),
            mock.patch.object(pilot_gesture, "gate", return_value=self.fence),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.binding = PILOT

    def mark(self):
        return decisions.mark_delegable(None, _Db(), 5, note="routine")


class MarkDelegableTest(_Fixture):
    def test_pilot_marks_with_trace_and_fence(self):
        result = self.mark()
        self.assertEqual(result["agent"], "pilote")
        self.assertEqual((result["signer"], result["delegation"], result["epoch"]), ("bureau", 272525, 7))
        self.assertEqual(result["digest"], decisions.delegable_digest(self.view))
        self.fence.hold.assert_called_once()
        pilot_gesture.gate.assert_called_once_with(None, mock.ANY, "decision", "delegable #5",
                                                   project="ameesh")
        work.note.assert_called_once()
        self.assertIn("by pilot pilote at epoch 7", work.note.call_args[0][2])
        self.assertEqual(decisions.delegable_mark(None, self.view)["event"], result["event"])

    def test_live_lease_is_required(self):
        for binding in (identity.Binding(name="pilote", source="session", ok=True),
                        identity.Binding(name="pilote", source="explicit", ok=True),
                        identity.Binding(name="pilote", source="runner", runner_id="r1", epoch=7, ok=False)):
            self.binding = binding
            with self.subTest(binding=binding), self.assertRaisesRegex(decisions.DecisionError, "lease"):
                self.mark()
        self.assertEqual(self.events.rows, [])

    def test_only_the_canonical_pilot_of_the_project(self):
        self.orchestrator = False
        with self.assertRaisesRegex(decisions.DecisionError, "canonical pilot"):
            self.mark()
        self.orchestrator = True
        self.view = _view(project="nexlink")
        self.item = dict(self.item, app="nexlink")
        with self.assertRaisesRegex(decisions.DecisionError, "canonical pilot"):
            self.mark()
        assignments.is_orchestrator.side_effect = RuntimeError("canon unreadable")
        self.view = _view()
        with self.assertRaisesRegex(decisions.DecisionError, "unreadable"):
            self.mark()

    def test_requester_and_signer_are_excluded(self):
        for name in ("dev", "bureau"):
            self.binding = identity.Binding(name=name, source="runner", runner_id="r1", epoch=7, ok=True)
            with self.subTest(name=name), self.assertRaisesRegex(decisions.DecisionError, "own delegation"):
                self.mark()

    def test_refused_without_lot_or_on_sensitive_lot(self):
        self.view = _view(lot=None)
        with self.assertRaisesRegex(decisions.DecisionError, "work item"):
            self.mark()
        self.view = _view()
        for cls in ({"class": "sensitive", "doubt": False}, {"class": "release", "doubt": False},
                    {"class": "normal", "doubt": True, "why": "no repository"}):
            self.cls = cls
            with self.subTest(cls=cls), self.assertRaisesRegex(decisions.DecisionError, "review-class"):
                self.mark()
        self.assertEqual(self.events.rows, [])

    def test_owner_domains_are_refused(self):
        for over in ({"category": "depense"}, {"category": "prod"}, {"category": "publication"},
                     {"key_provenance": True}, {"repair_plan": {"key": "k"}}, {"supersedes": 3},
                     {"question": "Signer 0674_bureau_delegation.sql pour le staging ?"},
                     {"recommend": None}, {"state": "answered"}):
            self.view = _view(**over)
            with self.subTest(over=over), self.assertRaises(decisions.DecisionError):
                self.mark()
        self.assertEqual(self.events.rows, [])

    def test_structured_owner_declarations_are_refused(self):
        for question in DECLARATIONS:
            self.view = _view(question=question)
            with self.subTest(question=question), self.assertRaisesRegex(
                    decisions.DecisionError, "owner-reserved"):
                self.mark()
        self.assertEqual(self.events.rows, [])

    def test_owner_option_scopes_are_refused(self):
        for options in OWNER_OPTIONS:
            self.view = _view(options=options, recommend=options[0]["key"])
            with self.subTest(options=options), self.assertRaisesRegex(
                    decisions.DecisionError, "owner-reserved"):
                self.mark()
        self.view = _view(question="Confirmer roadmap-date:ameesh#2@abc ?")
        with self.assertRaisesRegex(decisions.DecisionError, "owner-reserved"):
            self.mark()
        self.assertEqual(self.events.rows, [])

    def test_plain_text_with_url_or_colon_stays_free(self):
        self.view = _view(question="Garder le seuil (voir https://x.test/a-b:1) ? Note: oui",
                          options=[{"key": "a", "label": "oui, cf. #11458: ok"},
                                   {"key": "b", "label": "non"}])
        self.assertEqual(self.mark()["agent"], "pilote")

    def test_stale_epoch_refuses(self):
        pilot_gesture.gate.side_effect = pilot_gesture.GestureRefused("held by pilote-2 at epoch 8")
        with self.assertRaisesRegex(decisions.DecisionError, "epoch 8"):
            self.mark()


class SignMarkedDecisionTest(_Fixture):
    signer = {"by": "delegated", "agent": "bureau", "delegation": "§10", "decision": 272525}

    def check(self, text="a — saisi par le bureau, délégation §10, #272525", option="a", key="key"):
        return decisions.check_delegation(self.view, self.signer, text, key, cfg=None, db=_Db(),
                                          item=self.item, option=option)

    def test_marked_decision_signs_recommended_option_only(self):
        self.mark()
        self.assertEqual(self.check()["agent"], "pilote")
        for kwargs in ({"option": "b", "text": "b — saisi par le bureau, délégation §10, #272525"},
                       {"text": "a"}, {"key": None}):
            with self.subTest(kwargs=kwargs), self.assertRaises(decisions.DecisionError):
                self.check(**kwargs)

    def test_changed_request_voids_the_mark(self):
        self.mark()
        self.view = _view(question="Garder le seuil à 60 s ?")
        # without a mark, the request falls back to the staging migration path
        with self.assertRaises(decisions.DecisionError):
            self.check()

    def test_class_is_read_again_at_signature(self):
        self.mark()
        self.cls = {"class": "sensitive", "doubt": False}
        with self.assertRaisesRegex(decisions.DecisionError, "review-class"):
            self.check()

    def test_pilot_is_read_again_at_signature(self):
        self.mark()
        self.orchestrator = False
        with self.assertRaisesRegex(decisions.DecisionError, "canonical pilot"):
            self.check()
        self.orchestrator = True
        registry.get.side_effect = lambda db, name: {"name": name, "projects": ["nexlink"]}
        with self.assertRaisesRegex(decisions.DecisionError, "canonical pilot"):
            self.check()

    def test_structured_owner_declarations_are_refused_at_signature(self):
        for question in DECLARATIONS:
            self.view = _view(question=question)
            # a mark recorded however (older code, direct write) covers nothing
            self.events.record(decisions.DELEGABLE_EVENT, "decision:5", "ameesh", {
                "agent": "pilote", "digest": decisions.delegable_digest(self.view),
                "signer": "bureau", "delegation": 272525})
            with self.subTest(question=question), self.assertRaisesRegex(
                    decisions.DecisionError, "owner-reserved"):
                self.check()

    def test_owner_option_scopes_are_refused_at_signature(self):
        for options in OWNER_OPTIONS:
            self.view = _view(options=options, recommend=options[0]["key"])
            self.events.record(decisions.DELEGABLE_EVENT, "decision:5", "ameesh", {
                "agent": "pilote", "digest": decisions.delegable_digest(self.view),
                "signer": "bureau", "delegation": 272525})
            key = options[0]["key"]
            with self.subTest(options=options), self.assertRaisesRegex(
                    decisions.DecisionError, "owner-reserved"):
                self.check(text="%s — saisi par le bureau, délégation §10, #272525" % key,
                           option=key)

    def test_mark_from_requester_does_not_cover(self):
        self.events.record(decisions.DELEGABLE_EVENT, "decision:5", "ameesh", {
            "agent": "dev", "digest": decisions.delegable_digest(self.view),
            "signer": "bureau", "delegation": 272525})
        with self.assertRaisesRegex(decisions.DecisionError, "does not cover"):
            self.check()


class CanonicalPilotRoleTest(unittest.TestCase):
    """The alert override never confers the project's canonical pilot role."""

    cfg = types.SimpleNamespace(canon="home")
    row = {"name": "pilote", "canon": "A", "projects": ["ameesh"]}

    def check(self, cards, alerts):
        canon = _Canon("A", cards)
        with mock.patch("ameesh.canon.load_configured", return_value=[canon]), \
                mock.patch.object(registry, "get", return_value=dict(self.row)), \
                mock.patch("ameesh.agent_names.resolve", side_effect=lambda name, **kw: name), \
                mock.patch.dict(os.environ, {"AMEESH_ALERT_ORCHESTRATORS": alerts}):
            decisions.require_canonical_pilot(self.cfg, object(), "pilote", "ameesh")

    def test_canonical_pilot_role_is_accepted(self):
        self.check({"pilote": ["orchestrateur"]}, "")

    def test_alert_listed_member_is_not_a_canonical_pilot(self):
        with self.assertRaisesRegex(decisions.DecisionError, "canonical pilot"):
            self.check({"pilote": ["implementation"]}, "pilote")

    def test_alert_listing_does_not_keep_a_withdrawn_canonical_role(self):
        with self.assertRaisesRegex(decisions.DecisionError, "canonical pilot"):
            self.check({"pilote": []}, "pilote")


if __name__ == "__main__":
    unittest.main()
