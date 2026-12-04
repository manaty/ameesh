# SPDX-License-Identifier: AGPL-3.0-only
"""#9762 : la garde des liens refuse toute écriture sans `authority_version`."""
from ameesh import db as database
from ameesh import roadmap_project_links as links
from . import test_9654_roadmap_project_links as project_links_tests


class LinkAuthorityContractPostgresTest(project_links_tests.ProjectLinksTest):
    def test_direct_insert_without_marker_is_refused(self):
        lot = self.lot("Direct")
        with self.assertRaisesRegex(database.DbError, "authority version is required"):
            self.db.execute(
                "INSERT INTO roadmap_project_link_events "
                "(project_id,version,request_id,revision,action,relation,lot_id,actor) "
                "VALUES ('acme/routing',1,'direct','main@abc','attach','contribution',"
                "%s,'human:alex')", (lot,))
        self.assertEqual(links.link_history(self.db, "acme/routing"), [])

    def test_refusing_default_holds_without_the_guard(self):
        # The schema refuses the omission even when the business insert guard
        # is off: a storage-owner SQL writer cannot fall back to the N-1 shape.
        lot = self.lot("NoTrigger")
        self.db.execute("ALTER TABLE roadmap_project_link_events "
                        "DISABLE TRIGGER roadmap_project_link_insert_guard")
        try:
            with self.assertRaisesRegex(database.DbError, "authority version is required"):
                self.db.execute(
                    "INSERT INTO roadmap_project_link_events "
                    "(project_id,version,request_id,revision,action,relation,lot_id,actor) "
                    "VALUES ('acme/routing',1,'no-trigger','main@abc','attach',"
                    "'contribution',%s,'human:alex')", (lot,))
        finally:
            self.db.execute("ALTER TABLE roadmap_project_link_events "
                            "ENABLE TRIGGER roadmap_project_link_insert_guard")
        self.assertEqual(links.link_history(self.db, "acme/routing"), [])

    def test_contract_trigger_holds_without_the_guard(self):
        # 0634 carries its own trigger, so the refusal of an explicit null
        # does not depend on the business guard that #9747/#9768 replace.
        lot = self.lot("Contract")
        self.db.execute("ALTER TABLE roadmap_project_link_events "
                        "DISABLE TRIGGER roadmap_project_link_insert_guard")
        try:
            with self.assertRaisesRegex(database.DbError, "authority version is required"):
                self.db.execute(
                    "INSERT INTO roadmap_project_link_events "
                    "(project_id,version,request_id,revision,action,relation,lot_id,actor,"
                    "authority_version) VALUES ('acme/routing',1,'explicit-null','main@abc',"
                    "'attach','contribution',%s,'human:alex',NULL)", (lot,))
        finally:
            self.db.execute("ALTER TABLE roadmap_project_link_events "
                            "ENABLE TRIGGER roadmap_project_link_insert_guard")
        self.assertEqual(links.link_history(self.db, "acme/routing"), [])

    def test_null_and_unknown_versions_are_refused(self):
        lot = self.lot("Marker")
        for marker, message in ((None, "authority version is required"),
                                (0, "unsupported link authority version"),
                                (2, "unsupported link authority version")):
            with self.subTest(marker=marker):
                with self.assertRaisesRegex(database.DbError, message):
                    self.db.execute(
                        "INSERT INTO roadmap_project_link_events "
                        "(project_id,version,request_id,revision,action,relation,lot_id,actor,"
                        "authority_version) VALUES ('acme/routing',1,%s,'main@abc','attach',"
                        "'contribution',%s,'human:alex',%s)", ("marker-%s" % marker, lot, marker))
        self.assertEqual(links.link_history(self.db, "acme/routing"), [])

    def test_undelegated_actor_is_refused(self):
        lot = self.lot("Undelegated")
        with self.assertRaisesRegex(database.DbError, "not delegated"):
            self.db.execute(
                "INSERT INTO roadmap_project_link_events "
                "(project_id,version,request_id,revision,action,relation,lot_id,actor,"
                "authority_version) VALUES ('acme/routing',1,'outsider','main@abc','attach',"
                "'contribution',%s,'human:outsider',1)", (lot,))
        self.assertEqual(links.link_history(self.db, "acme/routing"), [])

    def test_agent_without_binding_is_refused(self):
        lot = self.lot("Unbound")
        with self.assertRaisesRegex(database.DbError, "authorized bound agent"):
            self.db.execute(
                "INSERT INTO roadmap_project_link_events "
                "(project_id,version,request_id,revision,action,relation,lot_id,actor,"
                "binding_id,authority_version) VALUES ('acme/routing',1,'unbound','main@abc',"
                "'attach','contribution',%s,'p9762-agent',NULL,1)", (lot,))
        self.assertEqual(links.link_history(self.db, "acme/routing"), [])

    def test_api_write_records_version_one(self):
        lot = self.lot("Api")
        self.change("lot", lot, 0, "api")
        self.assertEqual(self.db.query(
            "SELECT authority_version FROM roadmap_project_link_events"
            " WHERE request_id='api'")[0]["authority_version"], 1)


def load_tests(loader, tests, pattern):
    # Reuse the project-link fixtures without replaying their whole suite.
    names = ["LinkAuthorityContractPostgresTest." + name for name in (
        "test_direct_insert_without_marker_is_refused",
        "test_refusing_default_holds_without_the_guard",
        "test_contract_trigger_holds_without_the_guard",
        "test_null_and_unknown_versions_are_refused",
        "test_undelegated_actor_is_refused",
        "test_agent_without_binding_is_refused",
        "test_api_write_records_version_one")]
    return loader.loadTestsFromNames(names, module=__import__(__name__, fromlist=["*"]))
