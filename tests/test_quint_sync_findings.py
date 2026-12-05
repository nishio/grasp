"""Executable counterexamples to interpreting sync's complete flag as a full mirror."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

from grasp.cosense_cli import CosenseCliError, sync_from_cosense
from grasp.sqlite_store import SQLiteStore, import_export_to_sqlite


class HostedProject:
    """Each call observes the current project, including updated-descending pagination."""

    def __init__(self):
        self.pages = {}

    def put(self, title, *, updated, body):
        self.pages[title] = {
            "id": title.lower() * 24,
            "title": title,
            "created": 1,
            "updated": updated,
            "lines": [{"text": title}, {"text": body}],
        }

    def list_pages(self, project_url, *, sort, limit, skip):
        assert sort == "updated"
        ordered = sorted(self.pages.values(), key=lambda page: page["updated"], reverse=True)
        return {
            "count": len(ordered),
            "pages": [
                {
                    "id": page["id"], "title": page["title"], "updated": page["updated"],
                    "linesCount": len(page["lines"]),
                }
                for page in ordered[skip : skip + limit]
            ],
        }

    def read_page(self, page_url):
        return self.pages[unquote(page_url.rsplit("/", 1)[1])]

    def contents(self):
        return {title: page["lines"][1]["text"] for title, page in self.pages.items()}


class SyncCounterexamples(unittest.TestCase):
    def setUp(self):
        self.remote = HostedProject()
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)

    def import_current_export(self):
        directory = Path(self.tempdir.name)
        export = directory / "export.json"
        export.write_text(
            json.dumps({"name": "fixture", "pages": list(self.remote.pages.values())}),
            encoding="utf-8",
        )
        path = directory / "fixture.sqlite"
        import_export_to_sqlite(export, path)
        self.store = SQLiteStore(path, project="fixture")
        self.addCleanup(self.store.close)

    def sync(self, **options):
        return sync_from_cosense(
            self.store, "https://scrapbox.io/fixture/", client=self.remote, **options
        )

    def local_contents(self):
        contents = {}
        for entry in self.store.cosense_project_page_manifest().values():
            title = entry["title"]
            page = self.store.resolve_page(title)
            lines, _ = self.store.page_lines(page)
            contents[title] = lines[1].text
        return contents

    # Each recent scan starts at the newest entry and may stop at the first unchanged page.
    def test_recent_limit_then_rerun_omits_older_change(self):
        self.import_current_export()
        self.remote.put("B", updated=2, body="older")
        self.remote.put("A", updated=3, body="newer")
        self.sync(limit=1)
        result = self.sync(limit=100)
        if result["complete"]:
            self.assertEqual(self.local_contents(), self.remote.contents())

    # Restarting an interrupted full reconcile requires --full-reconcile to cover older pages.
    def test_switch_to_recent_after_interrupted_full_reconcile(self):
        self.import_current_export()
        self.remote.put("B", updated=2, body="older")
        self.remote.put("A", updated=3, body="newer")
        read_page = self.remote.read_page

        def fail_on_b(page_url):
            if page_url.endswith("/B"):
                raise CosenseCliError(
                    command=["cosense", "readPage", page_url],
                    error_class="permission", message="HTTP 403 Forbidden",
                )
            return read_page(page_url)

        with mock.patch.object(self.remote, "read_page", side_effect=fail_on_b):
            interrupted = self.sync(full_reconcile=True)
        self.assertFalse(interrupted["complete"])
        self.assertEqual(interrupted["updated"], 1)
        result = self.sync()
        if result["complete"]:
            self.assertEqual(self.local_contents(), self.remote.contents())

    def test_full_reconcile_never_tombstones_a_page_that_moved_to_the_top(self):
        self.remote.put("B", updated=2, body="present")
        self.remote.put("A", updated=3, body="first")
        self.import_current_export()
        list_pages = self.remote.list_pages

        def edit_after_first_list(project_url, *, sort, limit, skip):
            result = list_pages(project_url, sort=sort, limit=limit, skip=skip)
            if skip == 0:
                self.remote.put("B", updated=4, body="still present")
            return result

        with mock.patch.object(self.remote, "list_pages", side_effect=edit_after_first_list):
            self.sync(full_reconcile=True, batch_size=1)
        self.assertNotIn(self.remote.pages["B"]["id"], self.store.project_sync_tombstones())
        self.assertIsNotNone(self.store.resolve_page("B"))

    # The hosted list and individual body reads have no shared snapshot or revision token.
    @unittest.skip("Full reconciliation can observe different pages at different times.")
    def test_full_reconcile_returns_a_snapshot_that_existed_during_the_run(self):
        self.remote.put("A", updated=1, body="A0")
        self.remote.put("B", updated=2, body="B1")
        self.import_current_export()
        self.remote.put("A", updated=3, body="A1")
        snapshots = [self.remote.contents()]
        read_page = self.remote.read_page

        def edit_before_read(page_url):
            if len(snapshots) == 1:
                self.remote.put("B", updated=4, body="B2")
                snapshots.append(self.remote.contents())
                self.remote.put("A", updated=5, body="A2")
                snapshots.append(self.remote.contents())
            return read_page(page_url)

        with mock.patch.object(self.remote, "read_page", side_effect=edit_before_read):
            result = self.sync(full_reconcile=True)
        if result["complete"]:
            self.assertIn(self.local_contents(), snapshots)

    # Only --full-reconcile compares the local ID set with the entire hosted page list.
    @unittest.skip("Recent sync does not reconcile remote deletions.")
    def test_recent_complete_after_remote_deletion(self):
        self.remote.put("A", updated=2, body="gone")
        self.import_current_export()
        del self.remote.pages["A"]
        result = self.sync()
        if result["complete"]:
            self.assertEqual(self.local_contents(), self.remote.contents())

    # This fixture exposes identical list metadata and no body preview for the edited page.
    @unittest.skip("Full reconciliation selects bodies by observable metadata changes.")
    def test_full_reconcile_sees_same_timestamp_same_length_edit(self):
        self.remote.put("A", updated=2, body="previous")
        self.import_current_export()
        self.remote.put("A", updated=2, body="edited")
        result = self.sync(full_reconcile=True)
        if result["complete"]:
            self.assertEqual(self.local_contents(), self.remote.contents())

    def test_same_recent_retry_recovers_when_the_oldest_page_became_newest(self):
        self.import_current_export()
        self.remote.put("A", updated=2, body="initially oldest")
        self.remote.put("B", updated=3, body="waiting for download")
        read_page = self.remote.read_page

        def edit_a_then_fail_on_b(page_url):
            if page_url.endswith("/A"):
                self.remote.put("A", updated=4, body="now newest")
                return read_page(page_url)
            raise CosenseCliError(
                command=["cosense", "readPage", page_url],
                error_class="rate-limited", message="HTTP 429",
            )

        with mock.patch.object(self.remote, "read_page", side_effect=edit_a_then_fail_on_b):
            interrupted = self.sync()
        self.assertFalse(interrupted["complete"])
        self.assertEqual(interrupted["interrupted"]["title"], "B")
        self.assertEqual(self.local_contents(), {"A": "now newest"})

        # Same command, no error, no further server changes, ample scan limit.
        resumed = self.sync()
        self.assertTrue(resumed["complete"])
        self.assertEqual(self.local_contents(), self.remote.contents())

    def test_ctrl_c_after_sqlite_commit_does_not_commit_the_same_page_twice(self):
        self.import_current_export()
        self.remote.put("A", updated=2, body="only version")
        self.store.connection.executescript("""
            CREATE TABLE insert_history (page_id TEXT, updated INTEGER);
            CREATE TRIGGER record_page_insert AFTER INSERT ON pages
            BEGIN
                INSERT INTO insert_history VALUES (NEW.id, NEW.updated);
            END;
        """)
        upsert = self.store.upsert_cosense_pages
        interrupted = False

        def interrupt_once_after_commit(pages):
            nonlocal interrupted
            upsert(pages)
            # SQLite has committed; the caller has not cleared pending_pages yet.
            if not interrupted:
                interrupted = True
                raise KeyboardInterrupt

        with mock.patch.object(self.store, "upsert_cosense_pages", side_effect=interrupt_once_after_commit):
            with self.assertRaises(KeyboardInterrupt):
                self.sync(commit_every=1)
        resumed = self.sync(commit_every=1)
        self.assertTrue(resumed["complete"])
        self.assertEqual(self.local_contents(), self.remote.contents())

        # Read from another connection so rolled-back or uncommitted inserts cannot count.
        reader = sqlite3.connect(Path(self.tempdir.name) / "fixture.sqlite")
        self.addCleanup(reader.close)
        history = reader.execute("SELECT page_id, updated FROM insert_history ORDER BY rowid").fetchall()
        self.assertEqual(history, [(self.remote.pages["A"]["id"], 2)])

    def test_full_reconcile_rechecks_a_deletion_if_original_id_is_restored(self):
        self.remote.put("A", updated=2, body="original")
        self.import_current_export()
        original = self.remote.pages.pop("A")
        list_pages = self.remote.list_pages

        def restore_after_list(project_url, *, sort, limit, skip):
            result = list_pages(project_url, sort=sort, limit=limit, skip=skip)
            # The list is already a snapshot. Restore the *same* page ID before
            # the client uses this empty list to mark its saved page deleted.
            self.remote.pages["A"] = {**original, "updated": 3}
            return result

        with mock.patch.object(self.remote, "list_pages", side_effect=restore_after_list):
            self.sync(full_reconcile=True)
        self.assertIn(original["id"], {p["id"] for p in self.remote.pages.values()})
        self.assertNotIn(original["id"], self.store.project_sync_tombstones())
