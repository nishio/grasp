"""Full reconcile of distinct IDs with the same normalized spelling."""

import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote

from grasp.cosense_cli import CosenseCliError, sync_from_cosense
from grasp.sqlite_store import SQLiteStore, ensure_store_schema


def hosted_page(page_id, title, updated, *body):
    return {
        "id": page_id, "title": title, "updated": updated,
        "lines": [{"text": text, "updated": updated} for text in (title, *body)],
    }


class ManifestClient:
    def __init__(self, pages):
        self.pages = {page["title"]: page for page in pages}

    def list_pages(self, project_url, *, sort, limit, skip):
        assert sort == "updated"
        ordered = sorted(self.pages.values(), key=lambda page: page["updated"], reverse=True)
        return {
            "count": len(ordered),
            "pages": [
                {
                    "id": p["id"], "title": p["title"], "updated": p["updated"],
                    "linesCount": len(p["lines"]),
                }
                for p in ordered[skip : skip + limit]
            ],
        }

    def read_page(self, page_url):
        return self.pages[unquote(page_url.rsplit("/", 1)[1])]


class RenameBeforeReadClient(ManifestClient):
    """Move the listed page after listing, immediately before the first body request."""

    def __init__(self, old_url_reply):
        self.original_id = "a" * 24
        super().__init__([hosted_page(self.original_id, "Old", 1)])
        self.old_url_reply = old_url_reply
        self.renamed = False

    def read_page(self, page_url):
        if not self.renamed:
            del self.pages["Old"]
            self.pages["New"] = hosted_page(self.original_id, "New", 2)
            if self.old_url_reply == "replacement":
                self.pages["Old"] = hosted_page("b" * 24, "Old", 3)
            self.renamed = True
        title = unquote(page_url.rsplit("/", 1)[1])
        if title in self.pages:
            return self.pages[title]
        if self.old_url_reply == "error":
            raise CosenseCliError(command=["readPage", page_url], error_class="permission", message="HTTP 403 Forbidden")
        return {"title": title, "persistent": False, "lines": []}


class IdentityFixture(unittest.TestCase):
    def seed(self, *pages):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "fixture.sqlite"
        ensure_store_schema(path)
        self.store = SQLiteStore(path, project="fixture")
        self.addCleanup(self.store.close)
        self.store.replace_project_with_cosense_pages("fixture", list(pages))

    def reconcile(self, *pages):
        return self.reconcile_with(ManifestClient(pages))

    def reconcile_with(self, client):
        return sync_from_cosense(
            self.store, "https://scrapbox.io/fixture/", client=client,
            full_reconcile=True, commit_every=1,
        )


class SeparatePageTests(IdentityFixture):
    def test_rename_during_body_read_leaves_store_untouched_until_relisted(self):
        for reply in ("nonpersistent", "replacement"):
            with self.subTest(reply=reply):
                self.seed()
                client = RenameBeforeReadClient(reply)
                interrupted = self.reconcile_with(client)
                self.assertFalse(interrupted["complete"])
                self.assertEqual(interrupted["interrupted"]["error_class"], "page-identity-changed")
                self.assertEqual(self.store.cosense_project_page_manifest(), {})

                self.assertTrue(self.reconcile_with(client)["complete"])
                self.assertEqual(self.store.resolve_page("New").id, client.original_id)
                if reply == "replacement":
                    self.assertEqual(self.store.resolve_page("Old").id, "b" * 24)

    def test_fetch_and_tombstone_keep_distinct_ids(self):
        german = hosted_page("a" * 24, "Straße", 1, "German")
        ascii_name = hosted_page("b" * 24, "Strasse", 1, "ASCII")
        self.seed()
        result = self.reconcile(german, ascii_name)
        self.assertTrue(result["complete"])
        for page in (german, ascii_name):
            record = self.store.read(page_id=page["id"])
            self.assertEqual([line["text"] for line in record["lines"]],
                             [line["text"] for line in page["lines"]])
        self.assertTrue(self.store.read("Straße")["ambiguity"])

        result = self.reconcile(ascii_name)
        self.assertTrue(result["complete"])
        self.assertEqual(set(self.store.project_sync_tombstones()), {german["id"]})
        self.assertEqual(self.store.resolve_page("Strasse").id, ascii_name["id"])

    def test_old_title_read_error_interrupts_full_reconcile(self):
        self.seed()
        client = RenameBeforeReadClient("error")
        result = self.reconcile_with(client)
        self.assertTrue(client.renamed)
        self.assertFalse(result["complete"])
        self.assertEqual(result["interrupted"]["error_class"], "permission")
