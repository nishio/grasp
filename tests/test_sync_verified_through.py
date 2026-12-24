"""Recent sync scans down to the point the last import or finished sync verified.

Before, recent sync stopped at the first unchanged page in updated-desc order, so an
older change below a newer page that was already up to date was never reached by
recent sync (only by --full-reconcile), while the run still reported complete=True.
The three cases are the counterexamples the blind Quint writer found (2026-11-30).
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

from grasp.cosense_cli import CosenseCliError, sync_from_cosense
from grasp.sqlite_store import SQLiteStore, cosense_sync_verified_through_key, import_export_to_sqlite


class HostedProject:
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
                {"id": page["id"], "title": page["title"], "updated": page["updated"], "linesCount": len(page["lines"])}
                for page in ordered[skip : skip + limit]
            ],
        }

    def read_page(self, page_url):
        return self.pages[unquote(page_url.rsplit("/", 1)[1])]

    def contents(self):
        return {title: page["lines"][1]["text"] for title, page in self.pages.items()}


class SyncVerifiedThroughTests(unittest.TestCase):
    def setUp(self):
        self.remote = HostedProject()
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)

    def import_current_export(self):
        directory = Path(self.tempdir.name)
        export = directory / "export.json"
        export.write_text(json.dumps({"name": "fixture", "pages": list(self.remote.pages.values())}), encoding="utf-8")
        path = directory / "fixture.sqlite"
        import_export_to_sqlite(export, path)
        self.store = SQLiteStore(path, project="fixture")
        self.addCleanup(self.store.close)

    def sync(self, **options):
        return sync_from_cosense(self.store, "https://scrapbox.io/fixture/", client=self.remote, **options)

    def local_contents(self):
        contents = {}
        for entry in self.store.cosense_project_page_manifest().values():
            page = self.store.resolve_page(entry["title"])
            lines, _ = self.store.page_lines(page)
            contents[entry["title"]] = lines[1].text
        return contents

    def test_import_records_the_newest_export_time(self):
        self.remote.put("A", updated=5, body="a")
        self.remote.put("B", updated=7, body="b")
        self.import_current_export()
        self.assertEqual(self.store.cosense_sync_verified_through(), 7)

    def test_limit_cut_is_incomplete_and_a_larger_limit_reaches_the_older_change(self):
        self.import_current_export()
        self.remote.put("B", updated=2, body="older")
        self.remote.put("A", updated=3, body="newer")

        cut = self.sync(limit=1)
        self.assertFalse(cut["complete"])
        self.assertEqual(cut["diagnostic"]["type"], "recent_sync_limit_reached")
        self.assertEqual(self.store.cosense_sync_verified_through(), 0)

        result = self.sync(limit=100)
        self.assertTrue(result["complete"])
        self.assertEqual(self.local_contents(), self.remote.contents())
        self.assertEqual(self.store.cosense_sync_verified_through(), 3)

    def test_recent_sync_after_an_interrupted_full_reconcile_fetches_the_rest(self):
        self.import_current_export()
        self.remote.put("B", updated=2, body="older")
        self.remote.put("A", updated=3, body="newer")
        read_page = self.remote.read_page

        def fail_on_b(page_url):
            if page_url.endswith("/B"):
                raise CosenseCliError(
                    command=["cosense", "readPage", page_url], error_class="permission", message="HTTP 403 Forbidden"
                )
            return read_page(page_url)

        with mock.patch.object(self.remote, "read_page", side_effect=fail_on_b):
            interrupted = self.sync(full_reconcile=True)
        self.assertFalse(interrupted["complete"])
        self.assertEqual(self.store.cosense_sync_verified_through(), 0)

        result = self.sync()
        self.assertTrue(result["complete"])
        self.assertEqual(self.local_contents(), self.remote.contents())

    def test_recent_sync_after_edits_during_a_full_reconcile_catches_up(self):
        self.remote.put("A", updated=1, body="A0")
        self.remote.put("B", updated=2, body="B1")
        self.import_current_export()
        self.remote.put("A", updated=3, body="A1")
        read_page = self.remote.read_page
        edited = []

        def edit_before_first_read(page_url):
            if not edited:
                edited.append(True)
                self.remote.put("B", updated=4, body="B2")
                self.remote.put("A", updated=5, body="A2")
            return read_page(page_url)

        with mock.patch.object(self.remote, "read_page", side_effect=edit_before_first_read):
            self.sync(full_reconcile=True)
        # The reconcile listed A at 3 and B at 2, so it read A2 but kept B1.
        self.assertEqual(self.local_contents(), {"A": "A2", "B": "B1"})
        self.assertEqual(self.store.cosense_sync_verified_through(), 3)

        result = self.sync()
        self.assertTrue(result["complete"])
        self.assertEqual(self.local_contents(), self.remote.contents())

    def test_store_without_a_point_keeps_the_old_stop_rule_and_says_so(self):
        self.remote.put("A", updated=1, body="a")
        self.import_current_export()
        project = self.store._require_project()
        with self.store.connection:
            self.store.connection.execute(
                "DELETE FROM metadata WHERE key = ?", (cosense_sync_verified_through_key(project),)
            )
        self.assertIsNone(self.store.cosense_sync_verified_through())

        result = self.sync()
        self.assertTrue(result["complete"])
        self.assertEqual(result["diagnostic"]["type"], "sync_without_verified_point")
        self.assertIsNone(self.store.cosense_sync_verified_through())

        self.sync(full_reconcile=True)
        self.assertEqual(self.store.cosense_sync_verified_through(), 1)

    def test_dry_run_does_not_move_the_point(self):
        self.import_current_export()
        self.remote.put("A", updated=3, body="a")
        self.sync(dry_run=True)
        self.assertEqual(self.store.cosense_sync_verified_through(), 0)


if __name__ == "__main__":
    unittest.main()
