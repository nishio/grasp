import tempfile
import unittest
from pathlib import Path
from unittest import mock

from grasp.cosense_cli import acquire_from_cosense, sync_from_cosense
from grasp.sqlite_store import SQLiteStore, ensure_store_schema
from test_quint_sync_findings import HostedProject


PROJECT_URL = "https://scrapbox.io/fixture/"


class AcquirableProject(HostedProject):
    def list_pages(self, project_url, *, sort, limit, skip, filter_name=None):
        return super().list_pages(project_url, sort=sort, limit=limit, skip=skip)


class FullManifestReviewTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "fixture.sqlite"
        ensure_store_schema(path)
        self.store = SQLiteStore(path, project="fixture")
        self.addCleanup(self.store.close)
        self.remote = AcquirableProject()
        for title, updated in (("A", 1), ("B", 3), ("C", 2)):
            self.remote.put(title, updated=updated, body=f"saved {title}")
        acquired = acquire_from_cosense(
            self.store, PROJECT_URL, project="fixture", client=self.remote, full_list=True,
        )
        self.assertEqual(acquired["coverage"], "full-list")

    def test_paginated_confirmation_preserves_a_page_present_throughout_both_scans(self):
        page_a = self.remote.pages["A"]
        page_b = self.remote.pages["B"]
        page_c = self.remote.pages.pop("C")
        list_pages = self.remote.list_pages
        scan_starts = 0

        def move_a_past_the_offset(project_url, *, sort, limit, skip):
            nonlocal scan_starts
            if skip == 0:
                scan_starts += 1
                if scan_starts == 2:
                    # The second scan starts with B,A, just like the first.
                    del self.remote.pages["C"]
                    self.remote.pages["B"] = {**page_b, "updated": 6}
            elif skip == 1 and scan_starts in (1, 2):
                # Replace B with C and edit A. This yields A,C, so offset 1
                # returns C. A exists continuously; both lists report B,C.
                del self.remote.pages["B"]
                edited_at = 5 if scan_starts == 1 else 8
                self.remote.pages["C"] = {**page_c, "updated": edited_at - 1}
                page_a["updated"] = edited_at
            return list_pages(project_url, sort=sort, limit=limit, skip=skip)

        with mock.patch.object(self.remote, "list_pages", side_effect=move_a_past_the_offset):
            result = sync_from_cosense(
                self.store, PROJECT_URL, client=self.remote, full_reconcile=True, batch_size=1,
            )
        self.assertEqual(self.remote.read_page(PROJECT_URL + "A")["id"], page_a["id"])
        self.assertIsNotNone(
            self.store.resolve_page("A"),
            f"Live page deleted locally: complete={result['complete']}, deleted={result['deleted']}",
        )
        self.assertNotIn(page_a["id"], self.store.project_sync_tombstones())

    def test_deletion_confirmation_requires_total_count_even_for_an_empty_response(self):
        with mock.patch.object(self.remote, "list_pages", return_value={"pages": []}):
            result = sync_from_cosense(self.store, PROJECT_URL, client=self.remote, full_reconcile=True)
        self.assertFalse(result["complete"])
        self.assertEqual(result["deleted"], 0)
        self.assertEqual(len(self.store.cosense_project_page_manifest()), 3)
        self.assertEqual(self.store.project_sync_tombstones(), {})

    def test_full_acquisition_keeps_pages_when_sync_names_a_different_remote(self):
        saved_ids = set(self.store.cosense_project_page_manifest())
        self.assertEqual(self.store.project_acquisition_metadata()["project_url"], PROJECT_URL)
        other_project = HostedProject()
        result = sync_from_cosense(
            self.store, "https://scrapbox.io/other/", client=other_project, full_reconcile=True,
        )
        self.assertEqual(
            set(self.store.cosense_project_page_manifest()), saved_ids,
            f"Wrong project removed saved pages: complete={result['complete']}, deleted={result['deleted']}",
        )
        self.assertEqual(self.store.project_sync_tombstones(), {})
        self.assertFalse(result["complete"])
        self.assertFalse(result["sync_allowed"])
        self.assertEqual(result["diagnostic"]["type"], "project_url_mismatch")

    def test_sync_checks_recorded_source_even_without_acquisition_metadata(self):
        self.store.replace_project_with_cosense_pages(
            "fixture", list(self.remote.pages.values()), source_export=f"cosense:{PROJECT_URL}",
        )
        before = self.store.metadata()
        with mock.patch.object(self.remote, "list_pages", wraps=self.remote.list_pages) as listings:
            for full in (True, False):
                for dry in (True, False):
                    with self.subTest(full_reconcile=full, dry_run=dry):
                        result = sync_from_cosense(
                            self.store, "https://scrapbox.io/other/", client=self.remote,
                            full_reconcile=full, dry_run=dry,
                        )
                        self.assertFalse(result["complete"])
                        self.assertEqual(result["diagnostic"]["expected_project_url"], PROJECT_URL)
            listings.assert_not_called()
        self.assertEqual(self.store.metadata(), before)
        self.assertEqual(len(self.store.cosense_project_page_manifest()), 3)
        self.assertTrue(sync_from_cosense(self.store, PROJECT_URL.rstrip("/"), client=self.remote)["complete"])
