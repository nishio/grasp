import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from grasp.cli import format_sync
from grasp.cosense_cli import CosenseCliError, sync_from_cosense
from grasp.sqlite_store import SQLiteStore, import_export_to_sqlite, parse_cosense_time
from test_cosense_cli import FIXTURE, ResumableSyncClient
from test_quint_sync_findings import HostedProject


PROJECT_URL = "https://scrapbox.io/fixture/"


class SyncControlTests(unittest.TestCase):
    def setUp(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.seed_page = next(page for page in FIXTURE["pages"] if page["title"] == "B")
        export = Path(tempdir.name) / "fixture.json"
        export.write_text(json.dumps({**FIXTURE, "pages": [self.seed_page]}), encoding="utf-8")
        self.store_path = Path(tempdir.name) / "fixture.sqlite"
        import_export_to_sqlite(export, self.store_path)

    def test_overlapping_recent_sync_keeps_the_other_writers_unfinished_page(self):
        hosted = HostedProject()
        hosted.put("A", updated=2, body="first plan")
        read = hosted.read_page
        with closing(SQLiteStore(self.store_path)) as first, closing(SQLiteStore(self.store_path)) as second:
            def edit_a_and_fail_on_c(url):
                if url.endswith("/C"):
                    raise CosenseCliError(command=["readPage", url], error_class="rate-limited", message="429")
                hosted.put("A", updated=4, body="newest")
                return read(url)

            def complete_other_sync_while_reading_a(url):
                # The first writer planned only A. The second also planned C.
                hosted.put("C", updated=3, body="still pending")
                with mock.patch.object(hosted, "read_page", side_effect=edit_a_and_fail_on_c):
                    interrupted = sync_from_cosense(second, PROJECT_URL, client=hosted)
                self.assertEqual(interrupted["interrupted"]["title"], "C")
                return read(url)

            with mock.patch.object(hosted, "read_page", side_effect=complete_other_sync_while_reading_a):
                self.assertTrue(sync_from_cosense(first, PROJECT_URL, client=hosted)["complete"])
            self.assertIsNone(second.resolve_page("C"))
            resumed = sync_from_cosense(second, PROJECT_URL, client=hosted)
            self.assertEqual(resumed["updated"], 1)
            self.assertIsNotNone(second.resolve_page("C"))
            self.assertFalse(any(".recent_sync_pending." in key for key in second.metadata()))

    def test_sync_retries_the_entire_batch_when_a_later_writer_wins(self):
        hosted = HostedProject()
        hosted.put("C", updated=1, body="first in the pending batch")
        hosted.put("A", updated=2, body="last in the pending batch")
        read = hosted.read_page
        with closing(SQLiteStore(self.store_path)) as slow, closing(SQLiteStore(self.store_path)) as fast:
            def save_new_version_while_reading_a(url):
                earlier = read(url)
                if url.endswith("/A"):
                    hosted.put("A", updated=3, body="saved by another writer")
                    fast.upsert_cosense_pages([hosted.pages["A"]])
                return earlier

            with mock.patch.object(hosted, "read_page", side_effect=save_new_version_while_reading_a):
                result = sync_from_cosense(slow, PROJECT_URL, client=hosted)
            self.assertFalse(result["complete"])
            self.assertEqual(result["interrupted"]["error_class"], "local-newer-conflict")
            self.assertEqual(result["updated"], 0)
            self.assertIsNone(slow.resolve_page("C"))
            self.assertEqual(slow.resolve_page("A").updated, 3)
            result = sync_from_cosense(slow, PROJECT_URL, client=hosted)
            self.assertTrue(result["complete"])
            self.assertEqual(result["updated"], 1)
            self.assertIsNotNone(slow.resolve_page("C"))

    def test_recent_inspection_limit_reports_how_to_check_older_changes(self):
        with closing(SQLiteStore(self.store_path)) as store:
            result = sync_from_cosense(store, PROJECT_URL, client=ResumableSyncClient(), limit=1)
            # A run cut off by --limit before the verified point is not complete (nishio, 2026-12-05).
            self.assertFalse(result["complete"])
            self.assertEqual(result["updated"], 1)
            self.assertEqual(result["diagnostic"]["type"], "recent_sync_limit_reached")
            self.assertIn("--limit", result["diagnostic"]["next_actions"][0])
            self.assertIn("--full-reconcile", result["diagnostic"]["next_actions"][0])

    def test_recent_and_full_sync_report_the_scope_of_a_completed_scan(self):
        client = ResumableSyncClient()
        with closing(SQLiteStore(self.store_path)) as store:
            with mock.patch.object(client, "list_pages", return_value={"count": 0, "pages": []}):
                recent = sync_from_cosense(store, PROJECT_URL, client=client)
                self.assertTrue(recent["complete"])
                self.assertIsNotNone(store.resolve_page("B"))
                self.assertIn("remote deletions unchecked", format_sync(recent))

                full = sync_from_cosense(store, PROJECT_URL, client=client, full_reconcile=True)
                self.assertTrue(full["complete"])
                self.assertIsNone(store.resolve_page("B"))
                self.assertIn("full hosted page list", format_sync(full))

    def test_ctrl_c_flushes_pending_pages_and_quiet_resume_commits_each_version_once(self):
        client = ResumableSyncClient()
        read_page = client.read_page
        upsert = SQLiteStore.upsert_cosense_pages
        committed = []

        def interrupt_at_n2(page_url):
            if page_url.endswith("/N2"):
                raise KeyboardInterrupt
            return read_page(page_url)

        def record_commit(store, pages):
            upsert(store, pages)
            committed.extend((page["id"], parse_cosense_time(page["updated"])) for page in pages)

        with mock.patch.object(SQLiteStore, "upsert_cosense_pages", record_commit):
            with closing(SQLiteStore(self.store_path)) as store:
                with mock.patch.object(client, "read_page", side_effect=interrupt_at_n2):
                    with self.assertRaises(KeyboardInterrupt):
                        sync_from_cosense(store, PROJECT_URL, client=client, commit_every=50)
            # Open a fresh connection, as a second invocation of grasp sync would.
            with closing(SQLiteStore(self.store_path)) as store:
                self.assertEqual(
                    {row["title"] for row in store.cosense_project_page_manifest().values()},
                    {"B", "N4", "N3"},
                )
                result = sync_from_cosense(store, PROJECT_URL, client=client, commit_every=50)
                self.assertTrue(result["complete"])
                expected_pages = [read_page(PROJECT_URL + title) for title in client.TITLES]
                self.assertCountEqual(
                    committed,
                    [(page["id"], parse_cosense_time(page["updated"])) for page in expected_pages],
                )
                expected_pages.append(self.seed_page)
                self.assertEqual(
                    set(store.cosense_project_page_manifest()),
                    {page["id"] for page in expected_pages},
                )
                for expected in expected_pages:
                    page = store.resolve_page(expected["title"])
                    self.assertEqual(page.id, expected["id"])
                    lines, _ = store.page_lines(page)
                    self.assertEqual([line.text for line in lines], [row["text"] for row in expected["lines"]])

    def test_permission_failure_on_second_manifest_batch_leaves_store_untouched(self):
        client = ResumableSyncClient()
        list_pages = client.list_pages

        def forbid_next_batch(project_url, *, sort, limit, skip):
            if skip:
                raise CosenseCliError(
                    command=["cosense", "listPages", project_url],
                    error_class="permission", message="HTTP 403 Forbidden",
                )
            return list_pages(project_url, sort=sort, limit=limit, skip=skip)

        with closing(SQLiteStore(self.store_path)) as store:
            manifest_before = store.cosense_project_page_manifest()
            metadata_before = store.metadata()
            with mock.patch.object(client, "list_pages", side_effect=forbid_next_batch):
                with self.assertRaises(CosenseCliError) as error:
                    sync_from_cosense(store, PROJECT_URL, client=client, full_reconcile=True, batch_size=1)
            self.assertEqual(error.exception.error_class, "permission")
            self.assertEqual(client.read_titles, [])
            self.assertEqual(store.cosense_project_page_manifest(), manifest_before)
            self.assertEqual(store.project_sync_tombstones(), {})
            self.assertEqual(store.metadata(), metadata_before)

    def test_incomplete_manifest_never_previews_or_applies_deletions(self):
        first = {"id": "a" * 24, "title": "A", "updated": 10}
        responses = [
            [{}],
            [{"count": 1, "pages": [{"title": "A"}]}],
            [{"count": 2, "pages": [first]}, {"count": 2, "pages": []}],
            [{"count": 2, "pages": [first]}, {"count": 1, "pages": []}],
            [{"count": 2, "pages": [first]}, {"count": 2, "pages": [first]}],
        ]
        with closing(SQLiteStore(self.store_path)) as store:
            for sequence in responses:
                for dry_run in (True, False):
                    with self.subTest(sequence=sequence, dry_run=dry_run):
                        client = ResumableSyncClient()
                        with mock.patch.object(client, "list_pages", side_effect=sequence):
                            result = sync_from_cosense(store, PROJECT_URL, client=client, full_reconcile=True,
                                                       batch_size=1, dry_run=dry_run)
                        self.assertFalse(result["complete"])
                        self.assertEqual(result["deleted_pages"], [])
                        self.assertEqual(client.read_titles, [])
                        self.assertIsNotNone(store.resolve_page("B"))
                        self.assertEqual(store.project_sync_tombstones(), {})

    def test_deletion_confirmation_failure_preserves_pages_and_reports_committed_reads(self):
        client = ResumableSyncClient()
        new_page = client.read_page(PROJECT_URL + "N1")
        error = CosenseCliError(command=["listPages"], error_class="permission", message="HTTP 403")
        lists = [{"count": 1, "pages": [new_page]}, error]
        with closing(SQLiteStore(self.store_path)) as store:
            with mock.patch.object(client, "list_pages", side_effect=lists):
                result = sync_from_cosense(store, PROJECT_URL, client=client, full_reconcile=True)
            self.assertFalse(result["complete"])
            self.assertEqual(result["interrupted"]["error_class"], "permission")
            self.assertEqual(result["updated"], 1)
            self.assertIsNotNone(store.resolve_page("N1"))
            self.assertIsNotNone(store.resolve_page("B"))
            self.assertEqual(store.project_sync_tombstones(), {})
