import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from grasp.cosense_cli import CosenseCliError, acquire_from_cosense, sync_from_cosense
from grasp.sqlite_store import SQLiteStore, import_export_to_sqlite
from test_quint_sync_findings import HostedProject


PROJECT_URL = "https://scrapbox.io/fixture/"


class RecentSyncReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.export = Path(temporary.name) / "export.json"
        self.db = Path(temporary.name) / "store.sqlite"
        self.export.write_text(json.dumps({"name": "fixture", "pages": []}), encoding="utf-8")
        import_export_to_sqlite(self.export, self.db)
        self.remote = HostedProject()

    def test_delayed_reader_cannot_revert_another_syncs_newer_page(self):
        self.remote.put("A", updated=2, body="earlier response")
        read = self.remote.read_page
        with closing(SQLiteStore(self.db)) as slow, closing(SQLiteStore(self.db)) as fast:
            def delay_response(url):
                earlier = read(url)
                self.remote.put("A", updated=3, body="latest saved version")
                self.remote.put("B", updated=4, body="now first in the list")
                with mock.patch.object(self.remote, "read_page", side_effect=read):
                    self.assertTrue(sync_from_cosense(fast, PROJECT_URL, client=self.remote)["complete"])
                self.assertEqual(fast.resolve_page("A").updated, 3)
                return earlier

            with mock.patch.object(self.remote, "read_page", side_effect=delay_response):
                sync_from_cosense(slow, PROJECT_URL, client=self.remote)

        # A normal rerun now encounters unchanged B first.
        with closing(SQLiteStore(self.db)) as reader:
            sync_from_cosense(reader, PROJECT_URL, client=self.remote)
            lines, _ = reader.page_lines(reader.resolve_page("A"))
            self.assertEqual(lines[1].text, "latest saved version")

    def test_upgrade_can_resume_or_report_an_old_incomplete_recent_sync(self):
        self.remote.put("A", updated=4, body="edited during the old sync")
        self.remote.put("B", updated=3, body="not saved before the old sync stopped")
        with closing(SQLiteStore(self.db)) as old_store:
            # The previous release fetched A after listing it at time 2, then
            # failed on B. It stored these summary fields but no pending IDs.
            old_store.upsert_cosense_pages([self.remote.pages["A"]])
            old_store.set_metadata({
                "last_sync_project": PROJECT_URL, "last_sync_mode": "recent",
                "last_sync_checked": "2", "last_sync_manifest_count": "0",
                "last_sync_deleted": "0", "last_sync_renamed": "0",
                "last_sync_updated": "2", "last_sync_committed": "1",
                "last_sync_complete": "false",
            })

        with closing(SQLiteStore(self.db)) as store:
            before = store.metadata()
            result = sync_from_cosense(store, PROJECT_URL, client=self.remote)
            self.assertFalse(result["complete"])
            self.assertIn("--full-reconcile", result["diagnostic"]["next_actions"][0])
            self.assertEqual(store.metadata(), before)
            self.assertIsNone(store.resolve_page("B"))

            with closing(SQLiteStore(self.db)) as other:
                other.replace_project_with_cosense_pages("another mirror", [])
                sync_from_cosense(other, "https://scrapbox.io/other/", client=HostedProject())
            store.project = "fixture"
            with mock.patch.object(self.remote, "read_page", side_effect=CosenseCliError([], "permission", "403")):
                self.assertFalse(sync_from_cosense(store, PROJECT_URL, client=self.remote, full_reconcile=True)["complete"])
            self.assertFalse(sync_from_cosense(store, PROJECT_URL, client=self.remote)["complete"])
            self.assertTrue(sync_from_cosense(store, PROJECT_URL, client=self.remote, full_reconcile=True,
                                              dry_run=True)["complete"])
            self.assertFalse(sync_from_cosense(store, PROJECT_URL, client=self.remote)["complete"])
            repaired = sync_from_cosense(store, PROJECT_URL, client=self.remote, full_reconcile=True)
            self.assertEqual((repaired["complete"], repaired["updated"]), (True, 1))
            self.assertIsNotNone(store.resolve_page("B"))
            self.assertTrue(sync_from_cosense(store, PROJECT_URL, client=self.remote)["complete"])

    def test_reimport_cannot_remove_another_projects_partial_acquisition(self):
        other_project = "fixture.recent_sync_pending.archive"
        self.remote.put("A", updated=1, body="saved in the partial collection")
        self.remote.put("B", updated=2, body="outside the collection")
        with closing(SQLiteStore(self.db)) as partial:
            acquired = acquire_from_cosense(partial, PROJECT_URL, project=other_project,
                                            seed_titles=["A"], client=self.remote)
            self.assertEqual(acquired["coverage"], "partial")
            self.assertFalse(sync_from_cosense(partial, PROJECT_URL, client=self.remote)["sync_allowed"])

            suffix = f".recent_sync_pending.{PROJECT_URL}#{'1' * 32}"
            own_plan = f"project.fixture{suffix}"
            neighbor_plan = f"project.{other_project}{suffix}"
            partial.set_metadata({own_plan: '["old"]', neighbor_plan: '["unfetched"]'})
            import_export_to_sqlite(self.export, self.db, project_name="fixture")
            self.assertNotIn(own_plan, partial.metadata())
            self.assertEqual(partial.metadata()[neighbor_plan], '["unfetched"]')
            result = sync_from_cosense(partial, PROJECT_URL, client=self.remote)
            self.assertEqual((result["sync_allowed"], partial.resolve_page("B") is None),
                             (False, True), "reimporting fixture enabled sync in its neighbor")
