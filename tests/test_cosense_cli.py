import io
from copy import deepcopy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

from grasp.cli import run_cross_project_acquire
from grasp.cosense_cli import (
    CosenseCliClient,
    CosenseCliError,
    acquire_from_cosense,
    classify_cosense_cli_failure,
    page_url_for_title,
    parse_cosense_page_url,
    refresh_page_from_cosense,
    retry_after_seconds_from_text,
    sync_change_reasons,
    sync_from_cosense,
)
from grasp.sqlite_store import (
    SQLiteStore, ensure_store_schema, import_export_to_sqlite, import_markdown_folder_to_sqlite, parse_cosense_time,
)


class FakeClient:
    def __init__(self):
        self.read_urls = []

    def list_pages(self, project_url, *, sort, limit, skip):
        self.project_url = project_url
        self.sort = sort
        self.limit = limit
        self.skip = skip
        return {
            "pages": [
                {
                    "id": "aaaaaaaaaaaaaaaaaaaaaaaa",
                    "title": "A",
                    "updated": "1970-01-01T09:00:20+09:00 (just now)",
                    "pin": 0,
                },
                {
                    "id": "bbbbbbbbbbbbbbbbbbbbbbbb",
                    "title": "B",
                    "updated": "1970-01-01T09:00:20+09:00 (just now)",
                    "pin": 0,
                },
            ]
        }

    def read_page(self, page_url):
        self.read_urls.append(page_url)
        return {
            "id": "aaaaaaaaaaaaaaaaaaaaaaaa",
            "title": "A",
            "persistent": True,
            "created": "1970-01-01T09:00:01+09:00 (just now)",
            "updated": "1970-01-01T09:00:20+09:00 (just now)",
            "views": 101,
            "lines": [
                {
                    "id": "hosted-line-a0",
                    "text": "A",
                    "created": "1970-01-01T09:00:01+09:00 (just now)",
                    "updated": "1970-01-01T09:00:20+09:00 (just now)",
                    "user": {"id": "u"},
                },
                {
                    "id": "hosted-line-a1",
                    "text": "updated [D]",
                    "created": "1970-01-01T09:00:01+09:00 (just now)",
                    "updated": "1970-01-01T09:00:20+09:00 (just now)",
                    "user": {"id": "u"},
                },
            ],
        }


class ExactPageClient:
    def __init__(self, page):
        self.page = page
        self.read_urls = []

    def read_page(self, page_url):
        self.read_urls.append(page_url)
        return self.page


class ManifestClient:
    def __init__(self, manifest, pages, *, read_errors=None):
        self.manifest = manifest
        self.pages = {page["title"]: page for page in pages}
        self.read_errors = read_errors or {}
        self.read_urls = []
        self.list_calls = []

    def list_pages(self, project_url, *, sort, limit, skip):
        self.list_calls.append({"sort": sort, "limit": limit, "skip": skip})
        return {
            "projectName": "fixture",
            "count": len(self.manifest),
            "pages": self.manifest[skip : skip + limit],
        }

    def read_page(self, page_url):
        self.read_urls.append(page_url)
        title = unquote(page_url.rsplit("/", 1)[-1])
        if title in self.read_errors:
            raise self.read_errors[title]
        return self.pages[title]


class FullReconcileClient:
    def __init__(self):
        self.read_urls = []
        self.list_calls = []

    def list_pages(self, project_url, *, sort, limit, skip):
        self.list_calls.append({"sort": sort, "limit": limit, "skip": skip})
        pages = [
            {
                "id": "aaaaaaaaaaaaaaaaaaaaaaaa",
                "title": "A Renamed",
                "updated": "1970-01-01T09:00:10+09:00 (same)",
                "linesCount": 2,
                "pin": 0,
                "linked": 3,
                "views": 101,
            },
            {
                "id": "cccccccccccccccccccccccc",
                "title": "C",
                "updated": "1970-01-01T09:00:05+09:00 (old)",
                "linesCount": 1,
                "pin": 0,
                "linked": 1,
                "views": 25,
            },
        ]
        return {
            "projectName": "fixture",
            "count": 2,
            "pages": pages[skip : skip + limit],
        }

    def read_page(self, page_url):
        self.read_urls.append(page_url)
        title = unquote(page_url.rstrip("/").rsplit("/", 1)[-1])
        pages = {
            "A Renamed": {
                "id": "aaaaaaaaaaaaaaaaaaaaaaaa",
                "title": "A Renamed",
                "persistent": True,
                "created": "1970-01-01T09:00:01+09:00 (just now)",
                "updated": "1970-01-01T09:00:10+09:00 (same)",
                "views": 101,
                "lines": [
                    {
                        "id": "hosted-line-a0",
                        "text": "A Renamed",
                        "created": "1970-01-01T09:00:01+09:00 (just now)",
                        "updated": "1970-01-01T09:00:10+09:00 (same)",
                        "user": {"id": "u"},
                    },
                    {
                        "id": "hosted-line-a1",
                        "text": "still links to [Missing]",
                        "created": "1970-01-01T09:00:01+09:00 (just now)",
                        "updated": "1970-01-01T09:00:10+09:00 (same)",
                        "user": {"id": "u"},
                    },
                ],
            },
            "C": {
                "id": "cccccccccccccccccccccccc",
                "title": "C",
                "persistent": True,
                "created": "1970-01-01T09:00:03+09:00 (just now)",
                "updated": "1970-01-01T09:00:05+09:00 (old)",
                "views": 25,
                "lines": [
                    {
                        "id": "hosted-line-c0",
                        "text": "C",
                        "created": "1970-01-01T09:00:03+09:00 (just now)",
                        "updated": "1970-01-01T09:00:05+09:00 (old)",
                        "user": {"id": "u"},
                    },
                ],
            },
        }
        return pages[title]


class FakeAcquireClient:
    def __init__(self):
        self.read_urls = []

    def search_full_text(self, project_url, query):
        self.project_url = project_url
        self.query = query
        return {
            "projectName": "remote",
            "count": 2,
            "pages": [
                {"id": "aaaaaaaaaaaaaaaaaaaaaaaa", "title": "A"},
                {"id": "bbbbbbbbbbbbbbbbbbbbbbbb", "title": "B"},
            ],
        }

    def list_pages(self, project_url, *, sort, limit, skip, filter_name=None):
        self.project_url = project_url
        self.sort = sort
        self.limit = limit
        self.skip = skip
        self.filter_name = filter_name
        return {
            "projectName": "remote",
            "count": 1,
            "pages": [
                {"id": "cccccccccccccccccccccccc", "title": "C"},
            ],
        }

    def read_page(self, page_url):
        self.read_urls.append(page_url)
        title = page_url.rsplit("/", 1)[-1]
        pages = {
            "A": {
                "id": "aaaaaaaaaaaaaaaaaaaaaaaa",
                "title": "A",
                "persistent": True,
                "created": "1970-01-01T09:00:01+09:00 (just now)",
                "updated": "1970-01-01T09:00:10+09:00 (just now)",
                "views": 100,
                "links": ["B"],
                "lines": [
                    {"text": "A", "created": "1970-01-01T09:00:01+09:00 (just now)", "updated": "1970-01-01T09:00:10+09:00 (just now)", "user": {"id": "u"}},
                    {"text": "links to [B]", "created": "1970-01-01T09:00:01+09:00 (just now)", "updated": "1970-01-01T09:00:10+09:00 (just now)", "user": {"id": "u"}},
                ],
            },
            "B": {
                "id": "bbbbbbbbbbbbbbbbbbbbbbbb",
                "title": "B",
                "persistent": True,
                "created": "1970-01-01T09:00:02+09:00 (just now)",
                "updated": "1970-01-01T09:00:20+09:00 (just now)",
                "views": 50,
                "links": ["Missing"],
                "lines": [
                    {"text": "B", "created": "1970-01-01T09:00:02+09:00 (just now)", "updated": "1970-01-01T09:00:20+09:00 (just now)", "user": {"id": "u"}},
                    {"text": "links to [Missing]", "created": "1970-01-01T09:00:02+09:00 (just now)", "updated": "1970-01-01T09:00:20+09:00 (just now)", "user": {"id": "u"}},
                ],
            },
            "C": {
                "id": "cccccccccccccccccccccccc",
                "title": "C",
                "persistent": True,
                "created": "1970-01-01T09:00:03+09:00 (just now)",
                "updated": "1970-01-01T09:00:30+09:00 (just now)",
                "views": 25,
                "links": [],
                "lines": [
                    {"text": "C", "created": "1970-01-01T09:00:03+09:00 (just now)", "updated": "1970-01-01T09:00:30+09:00 (just now)", "user": {"id": "u"}},
                ],
            },
        }
        return pages[title]


class ReusableListAcquireClient(FakeAcquireClient):
    def __init__(self):
        self.read_urls = []

    def list_pages(self, project_url, *, sort, limit, skip, filter_name=None):
        self.project_url = project_url
        self.sort = sort
        self.limit = limit
        self.skip = skip
        self.filter_name = filter_name
        pages = [
            {
                "id": "aaaaaaaaaaaaaaaaaaaaaaaa",
                "title": "A",
                "updated": "1970-01-01T09:00:10+09:00 (just now)",
                "pin": 0,
            },
            {
                "id": "bbbbbbbbbbbbbbbbbbbbbbbb",
                "title": "B",
                "updated": "1970-01-01T09:00:20+09:00 (just now)",
                "pin": 0,
            },
        ]
        return {
            "projectName": "remote",
            "count": 2,
            "pages": pages[skip : skip + limit],
        }

    def read_page(self, page_url):
        page = super().read_page(page_url)
        for index, line in enumerate(page["lines"]):
            line["id"] = f"hosted-{page['title'].lower()}-{index}"
        return page


class FailingAcquireClient:
    def read_page(self, page_url):
        raise CosenseCliError(
            command=["cosense", "readPage", page_url],
            error_class="command-env",
            message="cosense CLI command failed",
            returncode=127,
            stderr="/usr/bin/env: node: No such file or directory",
        )

    def search_full_text(self, project_url, query):
        return {"projectName": "remote", "count": 0, "pages": []}

    def list_pages(self, project_url, *, sort, limit, skip, filter_name=None):
        return {"projectName": "remote", "count": 0, "pages": []}


class NonpersistentAcquireClient(FakeAcquireClient):
    def read_page(self, page_url):
        page = super().read_page(page_url)
        if page["title"] == "A":
            return {**page, "persistent": False}
        return page


class CrossProjectAcquireClient:
    def __init__(self):
        self.read_urls = []

    def read_page(self, page_url):
        self.read_urls.append(page_url)
        title = unquote(page_url.rstrip("/").rsplit("/", 1)[-1])
        page_ids = {
            "PageA": "aaaaaaaaaaaaaaaaaaaaaaaa",
            "PageB": "bbbbbbbbbbbbbbbbbbbbbbbb",
        }
        link_line = {
            "PageA": "links [Shared] [/nishio/Origin]",
            "PageB": "links [Shared] [Other] [/nishio/Another]",
        }[title]
        return {
            "id": page_ids[title],
            "title": title,
            "persistent": True,
            "created": "1970-01-01T09:00:01+09:00 (just now)",
            "updated": "1970-01-01T09:00:10+09:00 (just now)",
            "views": 10,
            "links": [],
            "lines": [
                {"text": title, "created": "1970-01-01T09:00:01+09:00 (just now)", "updated": "1970-01-01T09:00:10+09:00 (just now)", "user": {"id": "u"}},
                {"text": link_line, "created": "1970-01-01T09:00:01+09:00 (just now)", "updated": "1970-01-01T09:00:10+09:00 (just now)", "user": {"id": "u"}},
            ],
        }

    def search_full_text(self, project_url, query):
        return {"projectName": "remote", "count": 0, "pages": []}

    def list_pages(self, project_url, *, sort, limit, skip, filter_name=None):
        return {"projectName": "remote", "count": 0, "pages": []}


FIXTURE = {
    "name": "fixture",
    "displayName": "fixture",
    "exported": 1,
    "users": [],
    "pages": [
        {
            "title": "A",
            "id": "aaaaaaaaaaaaaaaaaaaaaaaa",
            "created": 1,
            "updated": 10,
            "views": 100,
            "lines": [
                {"text": "A", "created": 1, "updated": 1, "userId": "u"},
                {"text": "links to [Missing]", "created": 1, "updated": 2, "userId": "u"},
            ],
        },
        {
            "title": "B",
            "id": "bbbbbbbbbbbbbbbbbbbbbbbb",
            "created": 1,
            "updated": 20,
            "views": 50,
            "lines": [
                {"text": "B", "created": 1, "updated": 1, "userId": "u"},
            ],
        },
    ],
}


RENAME_REWRITE_FIXTURE = {
    "name": "fixture",
    "pages": [
        {
            "id": "bbbbbbbbbbbbbbbbbbbbbbbb",
            "title": "B",
            "created": 1,
            "updated": 10,
            "lines": [
                {"text": "B", "updated": 10},
                {"text": "参照先は[旧名]です", "updated": 10},
                {"text": "末尾の説明文", "updated": 10},
            ],
        },
        {
            "id": "cccccccccccccccccccccccc",
            "title": "C",
            "created": 1,
            "updated": 5,
            "lines": [
                {"text": "C"},
                {"text": ""},
                {"text": "code:sample.py"},
                {"text": " print('[旧名]')"},
                {"text": "  indented()"},
                {"text": ""},
                {"text": "table:sample"},
                {"text": "\t名前\t値"},
                {"text": "\t旧名\t1"},
                {"text": "本文の続き"},
            ],
        },
    ],
}

RENAME_REWRITE_MANIFEST = [
    {
        "id": "bbbbbbbbbbbbbbbbbbbbbbbb",
        "title": "B",
        "updated": 10,
        "linesCount": 3,
        "charsCount": 33,
        "descriptions": ["参照先は[新名]です", "末尾"],
    },
    {
        "id": "cccccccccccccccccccccccc",
        "title": "C",
        "updated": 5,
        "linesCount": 10,
        "charsCount": 0,
        "descriptions": ["`print('[旧名]')`", "`indented()`", "`名前\t値`", "`旧名\t1`", "本文の続"],
    },
]


class CosenseCliSyncTests(unittest.TestCase):
    def test_parse_cosense_time(self):
        self.assertEqual(parse_cosense_time("1970-01-01T09:00:20+09:00 (just now)"), 20)

    def test_page_url_for_title(self):
        self.assertEqual(page_url_for_title("https://scrapbox.io/nishio/", "A B"), "https://scrapbox.io/nishio/A%20B")

    def test_parse_cosense_page_url_strips_query_and_preserves_fragment(self):
        result = parse_cosense_page_url("https://scrapbox.io/nishio/A%20B?x=1#hosted-line")
        self.assertEqual(result["project_url"], "https://scrapbox.io/nishio/")
        self.assertEqual(result["page_url"], "https://scrapbox.io/nishio/A%20B")
        self.assertEqual(result["title"], "A B")
        self.assertEqual(result["fragment"], "hosted-line")

    def test_parse_cosense_page_url_rejects_untrusted_origin(self):
        for page_url in (
            "https://example.com/nishio/A",
            "https://scrapbox.io.example.com/nishio/A",
            "https://attacker@scrapbox.io/nishio/A",
            "http://scrapbox.io/nishio/A",
            "https://scrapbox.io:8443/nishio/A",
        ):
            with self.subTest(page_url=page_url):
                with self.assertRaisesRegex(ValueError, "origin must be https://scrapbox.io"):
                    parse_cosense_page_url(page_url)

    def test_refresh_page_upserts_exact_newer_page_and_requests_reread(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            export_path.write_text(json.dumps(FIXTURE), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)
            client = ExactPageClient(FakeClient().read_page("ignored"))

            store = SQLiteStore(store_path, project="fixture", for_write=True)
            try:
                result = refresh_page_from_cosense(
                    store,
                    "https://scrapbox.io/fixture/A#hosted-line-a1",
                    client=client,
                )

                self.assertEqual(client.read_urls, ["https://scrapbox.io/fixture/A"])
                self.assertEqual(result["action"], "upserted")
                self.assertEqual(result["updated"], 1)
                self.assertTrue(result["store_current"])
                self.assertEqual(result["fragment"], "hosted-line-a1")
                self.assertTrue(result["read_after_refresh"]["required"])
                self.assertEqual(result["read_after_refresh"]["args"][-2:], ["--page-id", "aaaaaaaaaaaaaaaaaaaaaaaa"])
                self.assertEqual(store.search("updated")[0]["source_title"], "A")

                second = refresh_page_from_cosense(
                    store,
                    "https://scrapbox.io/fixture/A",
                    client=client,
                )
                self.assertEqual(second["action"], "cache-hit")
                self.assertEqual(second["updated"], 0)
                self.assertFalse(second["read_after_refresh"]["required"])
            finally:
                store.close()

    def test_refresh_page_same_timestamp_content_change_is_not_a_cache_hit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            export_path.write_text(json.dumps(FIXTURE), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)
            remote_page = {
                "id": "aaaaaaaaaaaaaaaaaaaaaaaa",
                "title": "A",
                "persistent": True,
                "created": 1,
                "updated": 10,
                "views": 100,
                "lines": [
                    {"id": "hosted-a0", "text": "A", "created": 1, "updated": 1, "user": {"id": "u"}},
                    {"id": "hosted-a1", "text": "changed in the same second", "created": 1, "updated": 10, "user": {"id": "u"}},
                ],
            }

            store = SQLiteStore(store_path, project="fixture", for_write=True)
            try:
                result = refresh_page_from_cosense(
                    store,
                    "https://scrapbox.io/fixture/A",
                    client=ExactPageClient(remote_page),
                )

                self.assertEqual(result["action"], "upserted")
                self.assertIn("content_changed", result["reasons"])
                self.assertEqual(store.search("same second")[0]["source_title"], "A")
            finally:
                store.close()

    def test_refresh_page_accepts_local_seconds_within_remote_minute_precision(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            fixture = json.loads(json.dumps(FIXTURE))
            fixture["pages"][0]["updated"] = 47
            export_path.write_text(json.dumps(fixture), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)
            remote_page = {
                "id": "aaaaaaaaaaaaaaaaaaaaaaaa",
                "title": "A",
                "persistent": True,
                "created": "1970-01-01T09:00+09:00 (same minute)",
                "updated": "1970-01-01T09:00+09:00 (same minute)",
                "views": 100,
                "lines": [
                    {"text": "A", "created": 1, "updated": 1, "user": {"id": "u"}},
                    {"text": "links to [Missing]", "created": 1, "updated": 2, "user": {"id": "u"}},
                ],
            }

            store = SQLiteStore(store_path, project="fixture", for_write=True)
            try:
                result = refresh_page_from_cosense(
                    store,
                    "https://scrapbox.io/fixture/A",
                    client=ExactPageClient(remote_page),
                )

                self.assertEqual(result["action"], "cache-hit")
                self.assertEqual(result["page_freshness"], "verified")
                self.assertEqual(result["remote"]["updated_precision_seconds"], 60)
                self.assertEqual(store.resolve_page("A").updated, 47)

                remote_page["lines"][1]["text"] = "changed within the same hosted minute"
                changed_result = refresh_page_from_cosense(
                    store,
                    "https://scrapbox.io/fixture/A",
                    client=ExactPageClient(remote_page),
                )
                self.assertEqual(changed_result["action"], "upserted")
                self.assertIn("content_changed", changed_result["reasons"])
                self.assertEqual(store.search("same hosted minute")[0]["source_title"], "A")
            finally:
                store.close()

    def test_refresh_page_line_id_enrichment_preserves_more_precise_local_updated(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            fixture = json.loads(json.dumps(FIXTURE))
            fixture["pages"][0]["updated"] = 47
            export_path.write_text(json.dumps(fixture), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)
            remote_page = {
                "id": "aaaaaaaaaaaaaaaaaaaaaaaa",
                "title": "A",
                "persistent": True,
                "created": "1970-01-01T09:00+09:00 (same minute)",
                "updated": "1970-01-01T09:00+09:00 (same minute)",
                "views": 100,
                "lines": [
                    {"id": "hosted-a-0", "text": "A", "created": 1, "updated": 1, "user": {"id": "u"}},
                    {"id": "hosted-a-1", "text": "links to [Missing]", "created": 1, "updated": 2, "user": {"id": "u"}},
                ],
            }

            store = SQLiteStore(store_path, project="fixture", for_write=True)
            try:
                result = refresh_page_from_cosense(
                    store,
                    "https://scrapbox.io/fixture/A",
                    client=ExactPageClient(remote_page),
                )

                self.assertEqual(result["action"], "upserted")
                self.assertEqual(result["reasons"], ["hosted_line_ids_missing"])
                page = store.resolve_page("A")
                self.assertEqual(page.updated, 47)
                lines, _ = store.page_lines(page)
                self.assertEqual([line.external_line_id for line in lines], ["hosted-a-0", "hosted-a-1"])
            finally:
                store.close()

    def test_refresh_page_keeps_definite_local_newer_conflict(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            fixture = json.loads(json.dumps(FIXTURE))
            fixture["pages"][0]["updated"] = 60
            export_path.write_text(json.dumps(fixture), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)
            remote_page = {
                "id": "aaaaaaaaaaaaaaaaaaaaaaaa",
                "title": "A",
                "persistent": True,
                "created": "1970-01-01T09:00+09:00 (older minute)",
                "updated": "1970-01-01T09:00+09:00 (older minute)",
                "views": 100,
                "lines": [
                    {"text": "A", "created": 1, "updated": 1, "user": {"id": "u"}},
                    {"text": "remote differs", "created": 1, "updated": 2, "user": {"id": "u"}},
                ],
            }

            store = SQLiteStore(store_path, project="fixture", for_write=True)
            try:
                result = refresh_page_from_cosense(
                    store,
                    "https://scrapbox.io/fixture/A",
                    client=ExactPageClient(remote_page),
                )

                self.assertEqual(result["action"], "local-newer-conflict")
                self.assertEqual(result["page_freshness"], "conflict")
                self.assertEqual(store.search("remote differs"), [])
            finally:
                store.close()

    def test_refresh_page_dry_run_does_not_mutate_store(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            export_path.write_text(json.dumps(FIXTURE), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)
            client = ExactPageClient(FakeClient().read_page("ignored"))

            store = SQLiteStore(store_path, project="fixture", for_write=True)
            try:
                result = refresh_page_from_cosense(
                    store,
                    "https://scrapbox.io/fixture/A",
                    client=client,
                    dry_run=True,
                )

                self.assertEqual(result["action"], "would-upsert")
                self.assertEqual(result["updated"], 0)
                self.assertFalse(result["store_current"])
                self.assertEqual(store.resolve_page("A").updated, 10)
                self.assertEqual(store.search("updated"), [])
            finally:
                store.close()

    def test_refresh_page_refuses_to_expand_partial_acquisition_namespace(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = Path(tmpdir) / "store.sqlite"
            ensure_store_schema(store_path)
            store = SQLiteStore(store_path, for_write=True)
            try:
                acquire_from_cosense(
                    store,
                    "https://scrapbox.io/remote/",
                    client=FakeAcquireClient(),
                    project="remote:slice",
                    searches=["needle"],
                    limit=10,
                )
                remote_c = FakeAcquireClient().read_page("https://scrapbox.io/remote/C")
                result = refresh_page_from_cosense(
                    store,
                    "https://scrapbox.io/remote/C",
                    client=ExactPageClient(remote_c),
                )

                self.assertFalse(result["refresh_allowed"])
                self.assertEqual(result["action"], "blocked")
                self.assertEqual(result["diagnostic"]["type"], "partial_acquisition_page_missing")
                self.assertIsNone(store.resolve_page("C"))
            finally:
                store.close()

    def test_refresh_page_refuses_unverified_cross_project_insert(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            export_path.write_text(json.dumps(FIXTURE), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)
            remote_page = {
                "id": "cccccccccccccccccccccccc",
                "title": "C",
                "persistent": True,
                "created": 1,
                "updated": 30,
                "lines": [{"text": "C"}],
            }

            store = SQLiteStore(store_path, project="fixture", for_write=True)
            try:
                result = refresh_page_from_cosense(
                    store,
                    "https://scrapbox.io/another-project/C",
                    client=ExactPageClient(remote_page),
                )

                self.assertEqual(result["action"], "blocked")
                self.assertEqual(result["diagnostic"]["type"], "project_identity_unverified")
                self.assertIsNone(store.resolve_page("C"))
            finally:
                store.close()

    def test_refresh_page_refuses_same_title_with_different_page_id(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            export_path.write_text(json.dumps(FIXTURE), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)
            remote_page = {
                "id": "cccccccccccccccccccccccc",
                "title": "A",
                "persistent": True,
                "created": 1,
                "updated": 30,
                "lines": [{"text": "A recreated"}],
            }

            store = SQLiteStore(store_path, project="fixture", for_write=True)
            try:
                result = refresh_page_from_cosense(
                    store,
                    "https://scrapbox.io/fixture/A",
                    client=ExactPageClient(remote_page),
                )

                self.assertEqual(result["action"], "blocked")
                self.assertEqual(result["diagnostic"]["type"], "page_identity_conflict")
                self.assertEqual(store.resolve_page("A").id, "aaaaaaaaaaaaaaaaaaaaaaaa")
            finally:
                store.close()

    def test_refresh_page_refuses_rename_onto_another_local_title(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            export_path.write_text(json.dumps(FIXTURE), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)
            remote_page = {
                "id": "aaaaaaaaaaaaaaaaaaaaaaaa",
                "title": "B",
                "persistent": True,
                "created": 1,
                "updated": 30,
                "lines": [{"text": "A renamed to B"}],
            }

            store = SQLiteStore(store_path, project="fixture", for_write=True)
            try:
                result = refresh_page_from_cosense(
                    store,
                    "https://scrapbox.io/fixture/B",
                    client=ExactPageClient(remote_page),
                )

                self.assertEqual(result["action"], "blocked")
                self.assertEqual(result["diagnostic"]["type"], "page_identity_conflict")
                self.assertEqual(store.resolve_page("A").id, "aaaaaaaaaaaaaaaaaaaaaaaa")
                self.assertEqual(store.resolve_page("B").id, "bbbbbbbbbbbbbbbbbbbbbbbb")
            finally:
                store.close()

    def test_refresh_page_returns_diagnostic_for_nonpersistent_page_without_id(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            export_path.write_text(json.dumps(FIXTURE), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)
            remote_page = {
                "title": "Transient",
                "persistent": False,
                "lines": [{"text": "Transient"}],
            }

            store = SQLiteStore(store_path, project="fixture", for_write=True)
            try:
                result = refresh_page_from_cosense(
                    store,
                    "https://scrapbox.io/fixture/Transient",
                    client=ExactPageClient(remote_page),
                )

                self.assertEqual(result["action"], "blocked")
                self.assertEqual(result["diagnostic"]["type"], "nonpersistent_page")
                self.assertEqual(result["remote"]["id"], "")
                self.assertIsNone(store.resolve_page("Transient"))
            finally:
                store.close()

    def test_refresh_page_rejects_persistent_response_without_title(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            export_path.write_text(json.dumps(FIXTURE), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)
            remote_page = {
                "id": "aaaaaaaaaaaaaaaaaaaaaaaa",
                "persistent": True,
                "updated": 30,
                "lines": [{"text": "malformed"}],
            }

            store = SQLiteStore(store_path, project="fixture", for_write=True)
            try:
                with self.assertRaisesRegex(ValueError, "must include title"):
                    refresh_page_from_cosense(
                        store,
                        "https://scrapbox.io/fixture/A",
                        client=ExactPageClient(remote_page),
                    )
            finally:
                store.close()

    def test_sync_upserts_changed_pages_until_unchanged(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            export_path.write_text(json.dumps(FIXTURE), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)

            store = SQLiteStore(store_path)
            client = FakeClient()
            try:
                result = sync_from_cosense(
                    store,
                    "https://scrapbox.io/nishio/",
                    client=client,
                    limit=10,
                )

                self.assertEqual(result["inspected"], 2)
                self.assertEqual(result["changed"], 1)
                self.assertEqual(result["updated"], 1)
                self.assertEqual(result["stopped_at"]["title"], "B")
                self.assertEqual(client.read_urls, ["https://scrapbox.io/nishio/A"])

                page = store.resolve_page("A")
                self.assertEqual(page.updated, 20)
                self.assertEqual(store.search("updated")[0]["source_title"], "A")
                self.assertEqual(store.backlinks("Missing"), [])
                self.assertEqual(store.unresolved_targets()[0]["title"], "D")
                lines, _truncated = store.page_lines(page)
                self.assertEqual([line.line_id for line in lines], ["aaaaaaaaaaaaaaaaaaaaaaaa:0", "aaaaaaaaaaaaaaaaaaaaaaaa:1"])
                self.assertEqual([line.external_line_id for line in lines], ["hosted-line-a0", "hosted-line-a1"])
                self.assertEqual(lines[1].to_dict()["external_line_id"], "hosted-line-a1")
                self.assertTrue(result["line_id_policy"]["hosted_line_id_persisted"])
            finally:
                store.close()

    def test_sync_description_comparison_handles_previews_and_blocks(self):
        cases = [
            ("plain prefix", ["B", "", "  参照先は[旧名]です", "末尾の説明文"], ["参照先は[旧名]です", "末尾"], []),
            ("code", ["B", "code:sample.py", " print('ok')", "  indented()", "after"],
             ["`print('ok')`", "`indented()`", "after"], []),
            ("nested code", ["B", " parent", " code:sample", "  child", "   nested", "after"],
             ["parent", "`child`", "`nested`", "after"], []),
            ("literal headers", ["B", "code:sample", " code:literal", " table:literal"],
             ["`code:literal`", "`table:literal`"], []),
            ("truncated code", ["B", "code:sample", " print('long suffix')"], ["`print('long"], []),
            ("code indentation", ["B", "code:sample", "   indented()"], ["`  indented()`"], []),
            ("inline code indentation", ["B", "`  literal`"], ["`  literal`"], []),
            ("table", ["B", "table:sample", "\t名前\t値", "\t旧名\t1", "after"],
             ["`名前\t値`", "`旧名\t1`", "after"], []),
            ("escaped table", ["B", "table:sample", "\t`旧名`\t1"], ["`\\`旧名\\`\t1`"], []),
            ("truncated escaped backtick", ["B", "code:sample", " quote `long suffix`"], [r"`quote \`"], []),
            ("escaped backtick is content", ["B", "code:sample", r" quote \tail"],
             [r"`quote \`"], ["descriptions_mismatch"]),
            ("renamed link", ["B", "参照先は[旧名]です"], ["参照先は[新名]です"], ["descriptions_mismatch"]),
            ("additional description", ["B", "本文"], ["本文", "追記"], ["descriptions_mismatch"]),
            ("ordered prefix", ["B", "古い先頭", "新しい先頭"], ["新しい先頭"], ["descriptions_mismatch"]),
            ("missing descriptions", ["B", "本文"], None, []),
            ("empty descriptions", ["B", "本文"], [], []),
            ("blank descriptions", ["B", "本文"], [""], []),
            ("malformed descriptions", ["B", "本文"], "本文", []),
            ("malformed entry", ["B", "本文"], [None], []),
        ]
        for name, lines, descriptions, expected in cases:
            with self.subTest(name=name):
                local_page = {"id": "bbbbbbbbbbbbbbbbbbbbbbbb", "title": "B", "updated": 10, "line_count": len(lines)}
                remote_page = {
                    "title": "B", "updated": 10, "linesCount": len(lines),
                    "charsCount": 0, "descriptions": descriptions,
                }
                reader = mock.Mock(return_value={"lines": [{"text": text} for text in lines]})
                self.assertEqual(sync_change_reasons(remote_page, local_page, local_page_reader=reader), expected)

    def test_sync_does_not_read_local_body_when_metadata_already_changed(self):
        reader = mock.Mock(side_effect=AssertionError("unnecessary local body read"))
        local_page = {"title": "B", "updated": 10, "line_count": 3}
        reasons = sync_change_reasons(
            {"title": "B", "updated": 20, "linesCount": 3, "descriptions": ["本文"]},
            local_page, local_page_reader=reader,
        )
        self.assertEqual(reasons, ["updated"])
        reader.assert_not_called()

    def test_sync_compares_descriptions_by_id_when_normalized_titles_collide(self):
        for full_reconcile in (False, True):
            for rewrite in (False, True):
                with self.subTest(full_reconcile=full_reconcile, rewrite=rewrite), tempfile.TemporaryDirectory() as tmpdir:
                    fixture = {
                        "name": "fixture",
                        "pages": [
                            {
                                "id": "aaaaaaaaaaaaaaaaaaaaaaaa", "title": "Straße", "updated": 10,
                                "lines": [{"text": "Straße"}, {"text": "参照先は[新名]です"}],
                            },
                            {
                                "id": "bbbbbbbbbbbbbbbbbbbbbbbb", "title": "Strasse", "updated": 20,
                                "lines": [{"text": "Strasse"}, {"text": "参照先は[旧名]です"}],
                            },
                        ],
                    }
                    remote_pages = deepcopy(fixture["pages"])
                    if rewrite:
                        remote_pages[1]["lines"][1]["text"] = "参照先は[新名]です"
                    manifest = [
                        {
                            "id": page["id"], "title": page["title"], "updated": page["updated"],
                            "linesCount": len(page["lines"]), "descriptions": [page["lines"][1]["text"]],
                        }
                        for page in reversed(remote_pages)
                    ]
                    export_path = Path(tmpdir) / "export.json"
                    store_path = Path(tmpdir) / "store.sqlite"
                    export_path.write_text(json.dumps(fixture), encoding="utf-8")
                    import_export_to_sqlite(export_path, store_path)
                    client = ManifestClient(manifest, remote_pages)
                    store = SQLiteStore(store_path)
                    try:
                        result = sync_from_cosense(
                            store, "https://scrapbox.io/fixture/", client=client,
                            full_reconcile=full_reconcile,
                        )
                        self.assertEqual(result["changed"], int(rewrite))
                        self.assertEqual(result["updated"], int(rewrite))
                        self.assertEqual(client.read_urls, ["https://scrapbox.io/fixture/Strasse"] if rewrite else [])
                        if rewrite:
                            self.assertEqual(result["changed_pages"][0]["id"], "bbbbbbbbbbbbbbbbbbbbbbbb")
                            self.assertEqual(result["changed_pages"][0]["reasons"], ["descriptions_mismatch"])
                        payload = store.read(page_id="bbbbbbbbbbbbbbbbbbbbbbbb")
                        self.assertEqual(payload["lines"][1]["text"], remote_pages[1]["lines"][1]["text"])

                        client.read_urls.clear()
                        repeated = sync_from_cosense(
                            store, "https://scrapbox.io/fixture/", client=client,
                            full_reconcile=full_reconcile,
                        )
                        self.assertEqual(repeated["changed"], 0)
                        self.assertEqual(client.read_urls, [])
                        if not full_reconcile:
                            self.assertEqual(repeated["stopped_at"]["id"], "bbbbbbbbbbbbbbbbbbbbbbbb")
                    finally:
                        store.close()

    def test_sync_does_not_refetch_encoded_previews_after_link_rewrite(self):
        cases = [
            ("helpfeel", ["? 参照先は[旧名]です"], ["`? 参照先は[新名]です`"]),
            ("command", ["$ echo '[旧名]'"], ["`$ echo '[新名]'`"]),
            ("escaped code", ["code:sample.js", " const name = `旧名`;"], [r"`const name = \`新名\`;`"]),
            ("closed truncated code", ["code:sample.py", " print('[旧名] and long suffix')"], ["`print('[新名]`"]),
            ("escaped truncated code", ["code:sample.js", " const name = `旧名 and long suffix`;"],
             [r"`const name = \`新名`"]),
        ]
        for full_reconcile in (False, True):
            for name, body, descriptions in cases:
                with self.subTest(name=name, full_reconcile=full_reconcile), tempfile.TemporaryDirectory() as tmpdir:
                    local_page = {
                        "id": "bbbbbbbbbbbbbbbbbbbbbbbb", "title": "B", "updated": 10,
                        "lines": [{"text": text} for text in ["B", *body]],
                    }
                    remote_page = deepcopy(local_page)
                    for line in remote_page["lines"]:
                        line["text"] = line["text"].replace("旧名", "新名")
                    manifest = [{
                        "id": remote_page["id"], "title": "B", "updated": 10,
                        "linesCount": len(remote_page["lines"]), "descriptions": descriptions,
                    }]
                    export_path = Path(tmpdir) / "export.json"
                    store_path = Path(tmpdir) / "store.sqlite"
                    export_path.write_text(json.dumps({"name": "fixture", "pages": [local_page]}), encoding="utf-8")
                    import_export_to_sqlite(export_path, store_path)
                    client = ManifestClient(manifest, [remote_page])
                    store = SQLiteStore(store_path)
                    try:
                        result = sync_from_cosense(
                            store, "https://scrapbox.io/fixture/", client=client,
                            full_reconcile=full_reconcile,
                        )
                        self.assertEqual(result["changed"], 1)
                        self.assertEqual(result["updated"], 1)
                        self.assertEqual(result["changed_pages"][0]["reasons"], ["descriptions_mismatch"])
                        self.assertEqual(client.read_urls, ["https://scrapbox.io/fixture/B"])

                        client.read_urls.clear()
                        repeated = sync_from_cosense(
                            store, "https://scrapbox.io/fixture/", client=client,
                            full_reconcile=full_reconcile,
                        )
                        self.assertEqual(repeated["changed"], 0)
                        self.assertEqual(client.read_urls, [])
                        if not full_reconcile:
                            self.assertEqual(repeated["stopped_at"]["id"], remote_page["id"])
                    finally:
                        store.close()

    def test_sync_detects_description_only_link_rewrite_without_known_rename(self):
        for full_reconcile in (False, True):
            with self.subTest(full_reconcile=full_reconcile), tempfile.TemporaryDirectory() as tmpdir:
                export_path = Path(tmpdir) / "export.json"
                store_path = Path(tmpdir) / "store.sqlite"
                export_path.write_text(json.dumps(RENAME_REWRITE_FIXTURE), encoding="utf-8")
                import_export_to_sqlite(export_path, store_path)
                remote_pages = deepcopy(RENAME_REWRITE_FIXTURE["pages"])
                remote_pages[0]["lines"][1]["text"] = "参照先は[新名]です"
                client = ManifestClient(RENAME_REWRITE_MANIFEST, remote_pages)

                store = SQLiteStore(store_path)
                try:
                    result = sync_from_cosense(
                        store, "https://scrapbox.io/fixture/", client=client,
                        batch_size=1, full_reconcile=full_reconcile,
                    )

                    self.assertEqual(result["changed"], 1)
                    self.assertEqual(result["updated"], 1)
                    self.assertEqual(result["changed_pages"][0]["reasons"], ["descriptions_mismatch"])
                    self.assertEqual(client.read_urls, ["https://scrapbox.io/fixture/B"])
                    self.assertEqual(len(client.list_calls), 2)
                    page = store.resolve_page("B")
                    self.assertEqual(page.updated, 10)
                    lines, _ = store.page_lines(page)
                    self.assertEqual(lines[1].text, "参照先は[新名]です")
                    self.assertEqual(lines[1].updated, 10)
                    self.assertEqual(store.search("新名")[0]["source_title"], "B")
                    self.assertEqual(store.backlinks("新名")[0].line_text, "参照先は[新名]です")
                    self.assertEqual(store.search("参照先は[旧名]です"), [])

                    client.read_urls.clear()
                    repeated = sync_from_cosense(
                        store, "https://scrapbox.io/fixture/", client=client,
                        full_reconcile=full_reconcile,
                    )
                    self.assertEqual(repeated["changed"], 0)
                    self.assertEqual(client.read_urls, [])
                finally:
                    store.close()

    def test_sync_refreshes_rename_sources_beyond_descriptions_and_recent_boundary(self):
        for full_reconcile in (False, True):
            for dry_run in (False, True):
                with self.subTest(full_reconcile=full_reconcile, dry_run=dry_run), tempfile.TemporaryDirectory() as tmpdir:
                    fixture = deepcopy(RENAME_REWRITE_FIXTURE)
                    fixture["pages"][0]["lines"][1]["text"] = "説明文"
                    fixture["pages"][0]["lines"][2]["text"] = "[旧名] と [旧名]"
                    fixture["pages"][1]["updated"] = 20
                    fixture["pages"].append({
                        "id": "aaaaaaaaaaaaaaaaaaaaaaaa", "title": "旧名",
                        "created": 1, "updated": 25, "lines": [{"text": "旧名"}],
                    })
                    remote_pages = deepcopy(fixture["pages"])
                    remote_pages[0]["lines"][2]["text"] = "[新名] と [新名]"
                    remote_pages[2].update(title="新名", updated=30, lines=[{"text": "新名"}])
                    manifest = deepcopy(RENAME_REWRITE_MANIFEST)
                    manifest[0]["descriptions"] = ["説明"]
                    manifest[1]["updated"] = 20
                    manifest = [
                        {"id": "aaaaaaaaaaaaaaaaaaaaaaaa", "title": "新名", "updated": 30, "linesCount": 1},
                        manifest[1], manifest[0],
                    ]
                    export_path = Path(tmpdir) / "export.json"
                    store_path = Path(tmpdir) / "store.sqlite"
                    export_path.write_text(json.dumps(fixture), encoding="utf-8")
                    import_export_to_sqlite(export_path, store_path)
                    client = ManifestClient(manifest, remote_pages)

                    store = SQLiteStore(store_path)
                    try:
                        result = sync_from_cosense(
                            store, "https://scrapbox.io/fixture/", client=client,
                            full_reconcile=full_reconcile, dry_run=dry_run,
                        )
                        self.assertEqual(result["changed"], 2)
                        self.assertEqual(result["updated"], 0 if dry_run else 2)
                        self.assertEqual(len(client.list_calls), 1)
                        self.assertEqual(result["changed_pages"][1]["reasons"], ["renamed_link_target"])
                        self.assertEqual(client.read_urls, [] if dry_run else [
                            "https://scrapbox.io/fixture/B",
                            page_url_for_title("https://scrapbox.io/fixture/", "新名"),
                        ])
                        lines, _ = store.page_lines(store.resolve_page("B"))
                        self.assertEqual(lines[2].text, "[旧名] と [旧名]" if dry_run else "[新名] と [新名]")
                    finally:
                        store.close()

    def test_sync_only_refetches_sources_of_the_renamed_spelling(self):
        def page(page_id, title, updated, *body):
            return {
                "id": page_id, "title": title, "updated": updated,
                "lines": [{"text": text} for text in (title, *body)],
            }

        sources = {"Straße": "Source sharp S", "Strasse": "Source double S"}
        pages = {
            "Straße": page("a" * 24, "Straße", 20),
            "Strasse": page("b" * 24, "Strasse", 20),
            "Source sharp S": page("c" * 24, "Source sharp S", 10, "Preview", "[Straße] [Straße]"),
            "Source double S": page("d" * 24, "Source double S", 10, "Preview", "[/fixture/Strasse]"),
        }
        project_url = "https://scrapbox.io/fixture/"
        for old, other, new in (
            ("Straße", "Strasse", "Renamed"),
            ("Strasse", "Straße", "Renamed"),
            ("Straße", "Strasse", "STRAẞE"),
        ):
            for full_reconcile in (False, True):
                with self.subTest(old=old, new=new, full_reconcile=full_reconcile), tempfile.TemporaryDirectory() as tmp:
                    export_path = Path(tmp) / "export.json"
                    store_path = Path(tmp) / "store.sqlite"
                    export_path.write_text(json.dumps({"name": "fixture", "pages": list(pages.values())}),
                                           encoding="utf-8")
                    import_export_to_sqlite(export_path, store_path)

                    remote = deepcopy(pages)
                    remote[old].update(title=new, updated=30, lines=[{"text": new}])
                    rewritten = remote[sources[old]]["lines"][-1]
                    rewritten["text"] = rewritten["text"].replace(old, new)
                    # Neither the preview nor the timestamp exposes the rewritten source line.
                    manifest = [
                        {"id": item["id"], "title": item["title"], "updated": item["updated"],
                         "linesCount": len(item["lines"]), "descriptions": [line["text"] for line in item["lines"][1:2]]}
                        for item in sorted(remote.values(), key=lambda item: item["updated"], reverse=True)
                    ]
                    denied_source = sources[other]
                    client = ManifestClient(manifest, remote.values(), read_errors={
                        denied_source: CosenseCliError(command=["cosense", "readPage"], error_class="permission",
                                                       message=f"Unexpected read of {denied_source}"),
                    })
                    store = SQLiteStore(store_path)
                    try:
                        result = sync_from_cosense(store, project_url, client=client, full_reconcile=full_reconcile)
                        self.assertEqual(client.read_urls.count(page_url_for_title(project_url, denied_source)), 0)
                        self.assertCountEqual(client.read_urls, [page_url_for_title(project_url, new),
                                                                page_url_for_title(project_url, sources[old])])
                        self.assertTrue(result["complete"])
                        self.assertEqual(result["fetch_order"], "rename-sources-first")
                        self.assertEqual(result["changed"], 2)
                        self.assertEqual(result["updated"], 2)
                        if not full_reconcile:
                            self.assertEqual(result["stopped_at"]["title"], other)
                        for title in sources.values():
                            lines, _ = store.page_lines(store.resolve_page(title))
                            self.assertEqual(lines[-1].text, remote[title]["lines"][-1]["text"])
                        client.read_urls.clear()
                        repeated = sync_from_cosense(store, project_url, client=client, full_reconcile=full_reconcile)
                        self.assertTrue(repeated["complete"])
                        self.assertEqual(client.read_urls, [])
                    finally:
                        store.close()

    def test_sync_expands_rename_sources_only_for_matching_target_project(self):
        for full_reconcile in (False, True):
            for dry_run in (False, True):
                for source_updated in (20, 21):
                    with self.subTest(full_reconcile=full_reconcile, dry_run=dry_run,
                                      source_updated=source_updated), tempfile.TemporaryDirectory() as tmpdir:
                        fixture = deepcopy(FIXTURE)
                        fixture["pages"][1]["lines"].extend([
                            {"text": "説明文"}, {"text": "[/other/A]"},
                        ])
                        for page_id, title, updated, link in (
                            ("c" * 24, "C", 10, "[A] と [/other/A] と [A]"),
                            ("d" * 24, "D", 5, "[/fixture/A]"),
                        ):
                            fixture["pages"].append({
                                "id": page_id, "title": title, "created": 1, "updated": updated,
                                "lines": [{"text": title}, {"text": "説明文"}, {"text": link}],
                            })
                        remote_pages = deepcopy(fixture["pages"])
                        remote_pages[0].update(title="A Renamed", updated=30)
                        remote_pages[0]["lines"][0]["text"] = "A Renamed"
                        remote_pages[1]["updated"] = source_updated
                        remote_pages[2]["lines"][2]["text"] = "[A Renamed] と [/other/A] と [A Renamed]"
                        remote_pages[3]["lines"][2]["text"] = "[/fixture/A Renamed]"
                        manifest = [
                            {"id": page["id"], "title": page["title"], "updated": page["updated"],
                             "linesCount": len(page["lines"])}
                            for page in remote_pages
                        ]
                        for page in manifest[1:]:
                            page["descriptions"] = ["説明文"]
                        export_path = Path(tmpdir) / "export.json"
                        store_path = Path(tmpdir) / "store.sqlite"
                        export_path.write_text(json.dumps(fixture), encoding="utf-8")
                        import_export_to_sqlite(export_path, store_path)
                        client = ManifestClient(manifest, remote_pages, read_errors={
                            "B": CosenseCliError(command=["cosense", "readPage"], error_class="permission",
                                                 message="unrelated page must not be fetched"),
                        } if source_updated == 20 else None)

                        store = SQLiteStore(store_path)
                        try:
                            result = sync_from_cosense(
                                store, "https://scrapbox.io/fixture/", client=client,
                                full_reconcile=full_reconcile, dry_run=dry_run,
                            )

                            expected_titles = ["A Renamed"] + (["B"] if source_updated == 21 else []) + ["C", "D"]
                            self.assertEqual([page["title"] for page in result["changed_pages"]], expected_titles)
                            self.assertEqual(result["changed"], len(expected_titles))
                            self.assertEqual(result["updated"], 0 if dry_run else len(expected_titles))
                            for page in result["changed_pages"]:
                                if page["title"] in ("C", "D"):
                                    self.assertEqual(page["reasons"], ["renamed_link_target"])
                                elif page["title"] == "B":
                                    self.assertNotIn("renamed_link_target", page["reasons"])
                            self.assertCountEqual(client.read_urls, [] if dry_run else [
                                page_url_for_title("https://scrapbox.io/fixture/", title)
                                for title in expected_titles
                            ])
                            self.assertEqual(len(client.list_calls), 1)
                            for before, after in zip(fixture["pages"][1:], remote_pages[1:]):
                                lines, _ = store.page_lines(store.resolve_page(before["title"]))
                                self.assertEqual(lines[2].text, (before if dry_run else after)["lines"][2]["text"])

                            if not dry_run:
                                client.read_urls.clear()
                                repeated = sync_from_cosense(
                                    store, "https://scrapbox.io/fixture/", client=client,
                                    full_reconcile=full_reconcile,
                                )
                                self.assertEqual(repeated["changed"], 0)
                                self.assertEqual(client.read_urls, [])
                        finally:
                            store.close()

    def test_recent_sync_skips_deleted_rename_source_and_persists_other_changes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fixture = deepcopy(FIXTURE)
            fixture["pages"][1]["lines"].append({"text": "[A]"})
            fixture["pages"].append({
                "id": "cccccccccccccccccccccccc", "title": "C", "created": 1, "updated": 5,
                "lines": [{"text": "C"}, {"text": "説明文"}, {"text": "[A]"}],
            })
            remote_pages = deepcopy(fixture["pages"])
            remote_pages[0].update(title="A Renamed", updated=30)
            remote_pages[0]["lines"][0]["text"] = "A Renamed"
            remote_pages[2]["lines"][2]["text"] = "[A Renamed]"
            manifest = [
                {"id": remote_pages[0]["id"], "title": "A Renamed", "updated": 30, "linesCount": 2},
                {"id": remote_pages[2]["id"], "title": "C", "updated": 5, "linesCount": 3,
                 "descriptions": ["説明文"]},
            ]
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            export_path.write_text(json.dumps(fixture), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)
            client = ManifestClient(manifest, [remote_pages[0], remote_pages[2]], read_errors={
                "B": CosenseCliError(command=["cosense", "readPage"], error_class="page-not-found",
                                     message="HTTP 404 Not Found"),
            })

            store = SQLiteStore(store_path)
            try:
                result = sync_from_cosense(store, "https://scrapbox.io/fixture/", client=client)

                self.assertEqual(result["changed"], 3)
                self.assertEqual(result["updated"], 2)
                self.assertEqual(result["stopped_at"]["title"], "C")
                self.assertEqual(result["skipped_nonpersistent"], [
                    {"title": "B", "url": "https://scrapbox.io/fixture/B"},
                ])
                self.assertEqual(len(client.list_calls), 1)
                self.assertEqual(client.read_urls, [
                    "https://scrapbox.io/fixture/B",
                    "https://scrapbox.io/fixture/C",
                    "https://scrapbox.io/fixture/A%20Renamed",
                ])
                self.assertEqual(store.cosense_project_page_manifest()[remote_pages[0]["id"]]["title"], "A Renamed")
                lines, _ = store.page_lines(store.resolve_page("C"))
                self.assertEqual(lines[2].text, "[A Renamed]")
                self.assertIsNotNone(store.resolve_page("B"))
                self.assertEqual(store.project_sync_tombstones(), {})

                client.read_urls.clear()
                repeated = sync_from_cosense(store, "https://scrapbox.io/fixture/", client=client)
                self.assertEqual(repeated["changed"], 0)
                self.assertEqual(repeated["updated"], 0)
                self.assertEqual(client.read_urls, [])
            finally:
                store.close()

    def test_sync_resumes_after_429_while_refreshing_rename_sources(self):
        project_url = "https://scrapbox.io/fixture/"
        source_links = {"B": "[Original]", "C": "[Old]"}
        pages = [{"id": "a" * 24, "title": "Original", "updated": 15, "lines": [{"text": "Original"}]}]
        for title, link in source_links.items():
            pages.append({
                "id": title.lower() * 24, "title": title, "updated": 10,
                "lines": [{"text": title}, {"text": "Preview"}, {"text": link}],
            })
        old_page = {**pages[0], "title": "Old", "updated": 20, "lines": [{"text": "Old"}]}
        source_urls = {page_url_for_title(project_url, title) for title in source_links}

        class RateLimitSecondSource(ManifestClient):
            def read_page(self, page_url):
                if page_url in source_urls and source_urls.intersection(self.read_urls):
                    title = unquote(page_url.rsplit("/", 1)[-1])
                    self.read_errors[title] = CosenseCliError(
                        command=["cosense", "readPage", page_url], error_class="rate-limited",
                        message="HTTP 429 Too Many Requests",
                    )
                return super().read_page(page_url)

        for full_reconcile, new_title in ((False, "New"), (True, "New"), (False, "OLD"), (True, "OLD")):
            with self.subTest(full_reconcile=full_reconcile, new_title=new_title), tempfile.TemporaryDirectory() as tmpdir:
                remote = deepcopy(pages)
                remote[0].update(title=new_title, updated=30, lines=[{"text": new_title}])
                new_link = f"[{new_title}]"
                for source in remote[1:]:
                    source["lines"][-1]["text"] = new_link
                manifest = [
                    {"id": page["id"], "title": page["title"], "updated": page["updated"],
                     "linesCount": len(page["lines"]), "descriptions": [line["text"] for line in page["lines"][1:2]]}
                    for page in remote
                ]
                export_path = Path(tmpdir) / "export.json"
                store_path = Path(tmpdir) / "store.sqlite"
                export_path.write_text(json.dumps({"name": "fixture", "pages": pages}), encoding="utf-8")
                import_export_to_sqlite(export_path, store_path)
                failing = RateLimitSecondSource(manifest, remote)
                store = SQLiteStore(store_path)
                try:
                    # An older sync saved the target's first rename but left [Original] in B.
                    store.upsert_cosense_pages([old_page])
                    self.assertCountEqual([edge.source_title for edge in store.backlinks("Old")], source_links)
                    result = sync_from_cosense(store, project_url, client=failing,
                                               full_reconcile=full_reconcile, commit_every=1)
                finally:
                    store.close()
                self.assertFalse(result["complete"])
                self.assertEqual(result["interrupted"]["error_class"], "rate-limited")
                self.assertEqual(result["updated"], 1)
                self.assertCountEqual(failing.read_urls, source_urls)
                failed_title = result["interrupted"]["title"]
                self.assertEqual(failing.read_urls[-1], page_url_for_title(project_url, failed_title))

                store = SQLiteStore(store_path)
                try:
                    self.assertEqual(store.cosense_project_page_manifest()[pages[0]["id"]]["title"], "Old")
                    for title, old_link in source_links.items():
                        lines, _ = store.page_lines(store.resolve_page(title))
                        self.assertEqual(lines[-1].text, old_link if title == failed_title else new_link)

                    resumed = ManifestClient(manifest, remote)
                    result = sync_from_cosense(store, project_url, client=resumed,
                                               full_reconcile=full_reconcile, commit_every=1)
                    self.assertTrue(result["complete"])
                    self.assertEqual(result["updated"], 2)
                    self.assertCountEqual(resumed.read_urls, [page_url_for_title(project_url, title)
                                                             for title in (failed_title, new_title)])
                    self.assertEqual(store.cosense_project_page_manifest()[pages[0]["id"]]["title"], new_title)
                    for title in source_links:
                        lines, _ = store.page_lines(store.resolve_page(title))
                        self.assertEqual(lines[-1].text, new_link)
                finally:
                    store.close()

    def test_sync_preserves_other_fetch_failures_during_rename_source_expansion(self):
        cases = [
            (False, "B", "permission", 20),
            (False, "A Renamed", "page-not-found", 20),
            (False, "B", "page-not-found", 21),
            (True, "B", "page-not-found", 20),
        ]
        for full_reconcile, failed_title, error_class, source_updated in cases:
            with self.subTest(full_reconcile=full_reconcile, failed_title=failed_title,
                              error_class=error_class, source_updated=source_updated), tempfile.TemporaryDirectory() as tmpdir:
                fixture = deepcopy(FIXTURE)
                fixture["pages"][1]["lines"].append({"text": "[A]"})
                remote_page = deepcopy(fixture["pages"][0])
                remote_page.update(title="A Renamed", updated=30)
                remote_page["lines"][0]["text"] = "A Renamed"
                manifest = [
                    {"id": remote_page["id"], "title": "A Renamed", "updated": 30, "linesCount": 2},
                ]
                if full_reconcile or source_updated > 20:
                    manifest.append({"id": fixture["pages"][1]["id"], "title": "B",
                                     "updated": source_updated, "linesCount": 2})
                export_path = Path(tmpdir) / "export.json"
                store_path = Path(tmpdir) / "store.sqlite"
                export_path.write_text(json.dumps(fixture), encoding="utf-8")
                import_export_to_sqlite(export_path, store_path)
                error = CosenseCliError(command=["cosense", "readPage"], error_class=error_class,
                                        message="fetch failed")
                client = ManifestClient(manifest, [remote_page, fixture["pages"][1]], read_errors={failed_title: error})

                store = SQLiteStore(store_path)
                try:
                    result = sync_from_cosense(store, "https://scrapbox.io/fixture/", client=client,
                                               full_reconcile=full_reconcile)
                    self.assertFalse(result["complete"])
                    self.assertEqual(result["interrupted"]["title"], failed_title)
                    self.assertEqual(result["interrupted"]["error_class"], error_class)
                    self.assertEqual(store.cosense_project_page_manifest()[remote_page["id"]]["title"], "A")
                finally:
                    store.close()

    def test_full_reconcile_fetches_missing_renames_and_tombstones_deleted_pages(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            fixture = deepcopy(FIXTURE)
            fixture["pages"][1]["lines"].append({"text": "[A]"})
            export_path.write_text(json.dumps(fixture), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)

            store = SQLiteStore(store_path, project="fixture")
            client = FullReconcileClient()
            try:
                result = sync_from_cosense(
                    store,
                    "https://scrapbox.io/fixture/",
                    client=client,
                    batch_size=1,
                    full_reconcile=True,
                )

                self.assertEqual(result["mode"], "full-reconcile")
                self.assertEqual(result["inspected"], 2)
                self.assertEqual(result["manifest_count"], 2)
                self.assertEqual(result["changed"], 2)
                self.assertEqual(result["updated"], 2)
                self.assertEqual(result["missing_local"], 1)
                self.assertEqual(result["renamed"], 1)
                self.assertFalse(result["complete"])
                self.assertEqual(result["deleted"], 0)
                self.assertEqual(store.project_sync_tombstones(), {})
                self.assertIsNotNone(store.resolve_page("B"))
                self.assertIn("--batch-size 2", result["diagnostic"]["message"])
                self.assertEqual(result["hosted_line_ids_seen"], 3)
                self.assertTrue(result["line_id_policy"]["hosted_line_id_persisted"])
                self.assertEqual(
                    client.read_urls,
                    ["https://scrapbox.io/fixture/A%20Renamed", "https://scrapbox.io/fixture/C"],
                )
                confirmed = sync_from_cosense(
                    store, "https://scrapbox.io/fixture/", client=client, batch_size=2, full_reconcile=True,
                )
                self.assertTrue(confirmed["complete"])
                self.assertEqual(confirmed["deleted"], 1)

                renamed = store.resolve_page("A Renamed")
                self.assertIsNotNone(renamed)
                self.assertEqual(renamed.id, "aaaaaaaaaaaaaaaaaaaaaaaa")
                self.assertEqual(store.resolve_page("A").id, "aaaaaaaaaaaaaaaaaaaaaaaa")
                self.assertIsNone(store.resolve_page("B"))
                self.assertEqual(store.resolve_page("C").id, "cccccccccccccccccccccccc")

                lines, _ = store.page_lines(renamed)
                self.assertEqual([line.line_id for line in lines], ["aaaaaaaaaaaaaaaaaaaaaaaa:0", "aaaaaaaaaaaaaaaaaaaaaaaa:1"])
                self.assertEqual([line.external_line_id for line in lines], ["hosted-line-a0", "hosted-line-a1"])
                tombstones = store.project_sync_tombstones()
                self.assertIn("bbbbbbbbbbbbbbbbbbbbbbbb", tombstones)
                self.assertEqual(tombstones["bbbbbbbbbbbbbbbbbbbbbbbb"]["title"], "B")
                self.assertEqual(store.stats()["pages"], 2)
                self.assertTrue(result["line_id_policy"]["hosted_line_id_persisted"])
            finally:
                store.close()

    def test_full_reconcile_dry_run_does_not_mutate_store(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            export_path.write_text(json.dumps(FIXTURE), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)

            store = SQLiteStore(store_path, project="fixture")
            client = FullReconcileClient()
            try:
                result = sync_from_cosense(
                    store,
                    "https://scrapbox.io/fixture/",
                    client=client,
                    batch_size=2,
                    dry_run=True,
                    full_reconcile=True,
                )

                self.assertEqual(result["changed"], 2)
                self.assertEqual(result["updated"], 0)
                self.assertEqual(result["deleted"], 1)
                self.assertEqual(client.read_urls, [])
                self.assertEqual(store.resolve_page("A").title, "A")
                self.assertEqual(store.resolve_page("B").title, "B")
                self.assertEqual(store.project_sync_tombstones(), {})
            finally:
                store.close()

    def test_sync_rejects_wrong_hosted_project_before_read_or_reconciliation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = Path(tmpdir) / "store.sqlite"
            ensure_store_schema(store_path)
            store = SQLiteStore(store_path, project="local-alias")
            try:
                source = "https://scrapbox.io/example-one/"
                store.replace_project_with_cosense_pages(
                    "local-alias", [{"id": "original", "title": "Original", "lines": [{"text": "Existing"}]}],
                    source_export=f"cosense:{source}",
                    acquisition_metadata={"project_url": source, "coverage": "full-list"},
                )
                before = store.cosense_project_page_manifest()
                client = mock.Mock()
                for options in ({}, {"full_reconcile": True}, {"full_reconcile": True, "dry_run": True}):
                    result = sync_from_cosense(store, "https://scrapbox.io/example-two/", client=client, **options)
                    self.assertFalse(result["sync_allowed"])
                    self.assertFalse(result["complete"])
                    self.assertEqual(result["diagnostic"]["type"], "project_url_mismatch")
                    self.assertEqual(result["updated"], 0)
                    self.assertEqual(result["deleted"], 0)
                client.list_pages.assert_not_called()
                client.read_page.assert_not_called()
                self.assertEqual(store.cosense_project_page_manifest(), before)
                self.assertEqual(store.project_sync_tombstones(), {})
                self.assertNotIn("last_sync_project", store.metadata())

                client.list_pages.return_value = {"pages": []}
                matching = sync_from_cosense(store, source.rstrip("/"), client=client, dry_run=True)
                self.assertTrue(matching["sync_allowed"])
                client.list_pages.assert_called_once()

                command = subprocess.run(
                    [sys.executable, "-m", "grasp", "--store", str(store_path), "--project", "local-alias",
                     "--json", "sync", "https://scrapbox.io/example-two/", "--full-reconcile",
                     "--cosense-command", "/missing-cosense"],
                    capture_output=True, text=True,
                )
                self.assertEqual(command.returncode, 1, command.stderr)
                self.assertEqual(json.loads(command.stdout)["diagnostic"]["type"], "project_url_mismatch")
            finally:
                store.close()

    def test_sync_does_not_treat_markdown_project_as_a_hosted_mirror(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            wiki = root / "notes"
            wiki.mkdir()
            (wiki / "page.md").write_text("# Note", encoding="utf-8")
            path = root / "store.sqlite"
            import_markdown_folder_to_sqlite(wiki, path, project_name="notes")
            store = SQLiteStore(path, project="notes")
            try:
                client = mock.Mock()
                result = sync_from_cosense(store, "https://scrapbox.io/notes/", client=client, full_reconcile=True)
                self.assertEqual(result["diagnostic"]["type"], "not_cosense_mirror")
                self.assertFalse(result["complete"])
                client.list_pages.assert_not_called()
                self.assertIsNotNone(store.resolve_page("Note"))
            finally:
                store.close()

    def test_sync_refuses_partial_acquisition_namespace(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = Path(tmpdir) / "store.sqlite"
            ensure_store_schema(store_path)
            store = SQLiteStore(store_path)
            acquire_client = FakeAcquireClient()
            try:
                acquire_from_cosense(
                    store,
                    "https://scrapbox.io/remote/",
                    client=acquire_client,
                    project="remote:slice",
                    searches=["needle"],
                    limit=10,
                )
                result = sync_from_cosense(
                    store,
                    "https://scrapbox.io/remote/",
                    client=FullReconcileClient(),
                    full_reconcile=True,
                )

                self.assertFalse(result["sync_allowed"])
                self.assertEqual(result["diagnostic"]["type"], "partial_acquisition_not_syncable")
                self.assertEqual(result["inspected"], 0)
                self.assertEqual(result["changed"], 0)
            finally:
                store.close()

    def test_acquire_search_creates_project_and_records_partial_coverage(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = Path(tmpdir) / "store.sqlite"
            ensure_store_schema(store_path)
            store = SQLiteStore(store_path)
            client = FakeAcquireClient()
            try:
                result = acquire_from_cosense(
                    store,
                    "https://scrapbox.io/remote/",
                    client=client,
                    searches=["needle"],
                    limit=10,
                )

                self.assertEqual(result["project"], "remote:acquire")
                self.assertEqual(result["modes"], ["search"])
                self.assertEqual(result["coverage"], "partial")
                self.assertEqual(result["updated"], 2)
                self.assertEqual(client.read_urls, ["https://scrapbox.io/remote/A", "https://scrapbox.io/remote/B"])

                stats = store.stats()
                self.assertEqual(stats["pages"], 2)
                self.assertEqual(stats["acquisition"]["mode"], "search")
                self.assertEqual(stats["acquisition"]["coverage"], "partial")
                self.assertEqual(store.unresolved_targets()[0]["title"], "Missing")
            finally:
                store.close()

    def test_acquire_reuses_unchanged_pages_for_same_updated_window(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = Path(tmpdir) / "store.sqlite"
            ensure_store_schema(store_path)
            store = SQLiteStore(store_path)
            client = ReusableListAcquireClient()
            try:
                first = acquire_from_cosense(
                    store,
                    "https://scrapbox.io/remote/",
                    client=client,
                    full_list=True,
                    limit=2,
                )

                self.assertEqual(first["fetched"], 2)
                self.assertEqual(first["updated"], 2)
                self.assertEqual(first["reused"], 0)
                self.assertFalse(first["same_criteria_as_previous"])
                self.assertEqual(client.read_urls, ["https://scrapbox.io/remote/A", "https://scrapbox.io/remote/B"])
                stats = store.stats()
                self.assertEqual(stats["acquisition"]["criteria_fingerprint"], first["criteria_fingerprint"])
                self.assertEqual(stats["acquisition"]["candidate_window"]["updated_range"]["oldest_epoch"], 10)
                self.assertIn("a", stats["acquisition"]["page_manifest"])

                client.read_urls.clear()
                second = acquire_from_cosense(
                    store,
                    "https://scrapbox.io/remote/",
                    client=client,
                    full_list=True,
                    limit=2,
                )

                self.assertEqual(second["fetched"], 2)
                self.assertEqual(second["updated"], 0)
                self.assertEqual(second["remote_fetched"], 0)
                self.assertEqual(second["reused"], 2)
                self.assertTrue(second["same_criteria_as_previous"])
                self.assertEqual(client.read_urls, [])
                self.assertTrue(all(page["reused"] for page in second["pages"]))
                self.assertEqual(store.resolve_page("A").updated, 10)
                self.assertEqual(store.resolve_page("B").updated, 20)
                page_a = store.resolve_page("A")
                lines, _ = store.page_lines(page_a)
                self.assertEqual(
                    [line.external_line_id for line in lines],
                    ["hosted-a-0", "hosted-a-1"],
                )
            finally:
                store.close()

    def test_acquire_from_page_crawls_internal_links(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = Path(tmpdir) / "store.sqlite"
            ensure_store_schema(store_path)
            store = SQLiteStore(store_path)
            client = FakeAcquireClient()
            try:
                result = acquire_from_cosense(
                    store,
                    "https://scrapbox.io/remote/",
                    client=client,
                    project="remote:slice",
                    from_pages=["A"],
                    depth=1,
                    limit=10,
                )

                self.assertEqual(result["project"], "remote:slice")
                self.assertEqual(result["modes"], ["from-page"])
                self.assertEqual([page["title"] for page in result["pages"]], ["A", "B"])
                self.assertEqual(store.resolve_page("A").title, "A")
                self.assertEqual(store.resolve_page("B").title, "B")
            finally:
                store.close()

    def test_acquire_all_failed_returns_diagnostic_and_error_classes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = Path(tmpdir) / "store.sqlite"
            ensure_store_schema(store_path)
            store = SQLiteStore(store_path)
            client = FailingAcquireClient()
            try:
                result = acquire_from_cosense(
                    store,
                    "https://scrapbox.io/remote/",
                    client=client,
                    project="remote:semantic",
                    seed_titles=["A", "B"],
                    limit=10,
                )

                self.assertEqual(result["fetched"], 0)
                self.assertEqual(result["updated"], 0)
                self.assertEqual(result["diagnostic"]["type"], "all_failed")
                self.assertEqual(result["diagnostic"]["error_classes"], {"command-env": 2})
                self.assertIn("node is on PATH", result["diagnostic"]["next_actions"][0])
                self.assertEqual(result["failed_pages"][0]["error_class"], "command-env")
                self.assertEqual(result["failed_pages"][0]["returncode"], 127)
                self.assertIn("node", result["failed_pages"][0]["stderr"])

                stats = store.stats()
                self.assertEqual(stats["pages"], 0)
                self.assertEqual(stats["acquisition"]["diagnostic_type"], "all_failed")
                self.assertEqual(stats["acquisition"]["error_classes"], {"command-env": 2})
            finally:
                store.close()

    def test_acquire_partial_nonpersistent_diagnostic_is_not_fetch_failure(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = Path(tmpdir) / "store.sqlite"
            ensure_store_schema(store_path)
            store = SQLiteStore(store_path)
            client = NonpersistentAcquireClient()
            try:
                result = acquire_from_cosense(
                    store,
                    "https://scrapbox.io/remote/",
                    client=client,
                    searches=["needle"],
                    limit=10,
                )

                self.assertEqual(result["fetched"], 1)
                self.assertEqual([page["title"] for page in result["pages"]], ["B"])
                self.assertEqual(result["diagnostic"]["type"], "partial_nonpersistent")
                self.assertEqual(result["diagnostic"]["failed"], 0)
                self.assertEqual(result["diagnostic"]["skipped_nonpersistent"], 1)
                self.assertIn("nonpersistent", result["diagnostic"]["message"])
                self.assertEqual(result["diagnostic"]["error_classes"], {})
            finally:
                store.close()

    def test_cross_project_acquire_executes_seed_slices_and_restores_source_project(self):
        fixture = {
            "name": "nishio",
            "displayName": "nishio",
            "exported": 1,
            "users": [],
            "pages": [
                {
                    "title": "Source",
                    "id": "cccccccccccccccccccccccc",
                    "created": 1,
                    "updated": 1,
                    "views": 100,
                    "lines": [
                        {"text": "Source", "created": 1, "updated": 1, "userId": "u"},
                        {"text": "refs [/remote/PageA] and [/remote/PageB]", "created": 1, "updated": 1, "userId": "u"},
                    ],
                }
            ],
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            export_path.write_text(json.dumps(fixture, ensure_ascii=False), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)
            store = SQLiteStore(store_path, project="nishio")
            client = CrossProjectAcquireClient()
            try:
                result = run_cross_project_acquire(
                    store,
                    client=client,
                    limit=1,
                    sample_limit=1,
                    seed_limit=2,
                    acquire_limit=2,
                    page_sample_limit=2,
                    failed_sample_limit=2,
                    top_links_limit=5,
                    summary_sample_limit=2,
                    project_url_base="https://scrapbox.io/",
                    local_suffix="semantic",
                    dry_run=False,
                )

                self.assertEqual(result["source_project"], "nishio")
                self.assertFalse(result["dry_run"])
                self.assertEqual(result["summary"]["planned_projects"], 1)
                self.assertEqual(result["summary"]["attempted_projects"], 1)
                self.assertEqual(result["summary"]["succeeded_projects"], 1)
                self.assertEqual(result["summary"]["fetched_pages"], 2)
                self.assertEqual(client.read_urls, ["https://scrapbox.io/remote/PageA", "https://scrapbox.io/remote/PageB"])
                project = result["projects"][0]
                self.assertEqual(project["status"], "acquired")
                self.assertEqual(project["local_project"], "remote:semantic")
                self.assertEqual([page["title"] for page in project["page_sample"]], ["PageA", "PageB"])
                self.assertEqual(project["reciprocal_refs"]["mention_count"], 2)
                self.assertEqual(
                    {target["title"] for target in project["reciprocal_refs"]["top_targets"]},
                    {"Origin", "Another"},
                )
                self.assertEqual(project["top_internal_links"][0]["title"], "Shared")
                self.assertEqual(project["top_internal_links"][0]["link_count"], 2)
                self.assertEqual(store.project, "nishio")

                store.project = "remote:semantic"
                self.assertEqual(store.resolve_page("PageA").title, "PageA")
                self.assertEqual(store.resolve_page("PageB").title, "PageB")
            finally:
                store.close()

    def test_cross_project_acquire_summarizes_all_failed_project(self):
        fixture = {
            "name": "nishio",
            "displayName": "nishio",
            "exported": 1,
            "users": [],
            "pages": [
                {
                    "title": "Source",
                    "id": "cccccccccccccccccccccccc",
                    "created": 1,
                    "updated": 1,
                    "views": 100,
                    "lines": [
                        {"text": "Source", "created": 1, "updated": 1, "userId": "u"},
                        {"text": "refs [/remote/PageA] and [/remote/PageB]", "created": 1, "updated": 1, "userId": "u"},
                    ],
                }
            ],
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "export.json"
            store_path = Path(tmpdir) / "store.sqlite"
            export_path.write_text(json.dumps(fixture, ensure_ascii=False), encoding="utf-8")
            import_export_to_sqlite(export_path, store_path)
            store = SQLiteStore(store_path, project="nishio")
            client = FailingAcquireClient()
            try:
                result = run_cross_project_acquire(
                    store,
                    client=client,
                    limit=1,
                    sample_limit=1,
                    seed_limit=2,
                    acquire_limit=2,
                    page_sample_limit=2,
                    failed_sample_limit=2,
                    top_links_limit=5,
                    summary_sample_limit=2,
                    project_url_base="https://scrapbox.io/",
                    local_suffix="semantic",
                    dry_run=False,
                )

                self.assertEqual(result["summary"]["attempted_projects"], 1)
                self.assertEqual(result["summary"]["empty_projects"], 1)
                self.assertEqual(result["summary"]["failed_pages"], 2)
                self.assertEqual(result["summary"]["diagnostic_counts"], {"all_failed": 1})
                project = result["projects"][0]
                self.assertEqual(project["status"], "empty")
                self.assertEqual(project["diagnostic_type"], "all_failed")
                self.assertEqual(project["diagnostic"]["error_classes"], {"command-env": 2})
                self.assertEqual(project["failed_page_sample"][0]["error_class"], "command-env")
            finally:
                store.close()


class _RateLimitThenOkRunner:
    """Fake subprocess.run: raise a transient CalledProcessError N times, then succeed."""

    def __init__(self, fail_times, stdout='{"ok": true}', stderr="cosense readPage ...: HTTP 429 Too Many Requests"):
        self.fail_times = fail_times
        self.stdout = stdout
        self.stderr = stderr
        self.calls = 0

    def __call__(self, command, check, text, capture_output):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise subprocess.CalledProcessError(1, command, output="", stderr=self.stderr)
        return subprocess.CompletedProcess(command, 0, stdout=self.stdout, stderr="")


class RateLimitRetryTest(unittest.TestCase):
    def test_classify_429_as_rate_limited(self):
        self.assertEqual(
            classify_cosense_cli_failure(returncode=1, stderr="HTTP 429 Too Many Requests", stdout=""),
            "rate-limited",
        )
        self.assertEqual(
            classify_cosense_cli_failure(returncode=1, stderr="rate limit exceeded", stdout=""),
            "rate-limited",
        )

    def test_run_json_retries_then_succeeds_with_exponential_backoff(self):
        delays: list[float] = []
        client = CosenseCliClient(
            max_retries=5, base_delay_seconds=2.0, max_delay_seconds=60.0, sleep=delays.append
        )
        runner = _RateLimitThenOkRunner(fail_times=3)
        with mock.patch("grasp.cosense_cli.subprocess.run", runner):
            result = client.read_page("https://scrapbox.io/p/A")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(runner.calls, 4)  # 3 rate-limited attempts + 1 success
        self.assertEqual(delays, [2.0, 4.0, 8.0])  # 2*2**0, 2*2**1, 2*2**2

    def test_backoff_is_capped_at_max_delay(self):
        delays: list[float] = []
        client = CosenseCliClient(
            max_retries=6, base_delay_seconds=10.0, max_delay_seconds=15.0, sleep=delays.append
        )
        runner = _RateLimitThenOkRunner(fail_times=4)
        with mock.patch("grasp.cosense_cli.subprocess.run", runner):
            client.read_page("https://scrapbox.io/p/A")
        self.assertEqual(delays, [10.0, 15.0, 15.0, 15.0])  # 10, 20→15, 40→15, 80→15

    def test_run_json_gives_up_after_max_retries(self):
        delays: list[float] = []
        client = CosenseCliClient(
            max_retries=2, base_delay_seconds=1.0, max_delay_seconds=60.0, sleep=delays.append
        )
        runner = _RateLimitThenOkRunner(fail_times=99)
        with mock.patch("grasp.cosense_cli.subprocess.run", runner):
            with self.assertRaises(CosenseCliError) as ctx:
                client.read_page("https://scrapbox.io/p/A")
        self.assertEqual(ctx.exception.error_class, "rate-limited")
        self.assertEqual(runner.calls, 3)  # initial attempt + 2 retries
        self.assertEqual(delays, [1.0, 2.0])

    def test_classify_transient_5xx_as_transient_server_error(self):
        for stderr in (
            "cosense readPage ...: HTTP 503 Service Unavailable",
            "HTTP 502 Bad Gateway",
            "HTTP 504 Gateway Timeout",
        ):
            with self.subTest(stderr=stderr):
                self.assertEqual(
                    classify_cosense_cli_failure(returncode=1, stderr=stderr, stdout=""),
                    "transient-server-error",
                )

    def test_page_body_digits_are_not_misread_as_5xx(self):
        # stdout can carry page text; a bare "503" there must not look like an outage.
        self.assertEqual(
            classify_cosense_cli_failure(returncode=1, stderr="", stdout="line about 503 buses"),
            "command-failed",
        )

    def test_transient_5xx_is_retried_like_429(self):
        delays: list[float] = []
        client = CosenseCliClient(
            max_retries=5, base_delay_seconds=2.0, max_delay_seconds=60.0, sleep=delays.append
        )
        runner = _RateLimitThenOkRunner(
            fail_times=2, stderr="cosense readPage ...: HTTP 503 Service Unavailable"
        )
        with mock.patch("grasp.cosense_cli.subprocess.run", runner):
            result = client.read_page("https://scrapbox.io/p/A")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(runner.calls, 3)
        self.assertEqual(delays, [2.0, 4.0])

    def test_transient_5xx_gives_up_with_its_own_error_class(self):
        client = CosenseCliClient(max_retries=1, base_delay_seconds=1.0, sleep=lambda _: None)
        runner = _RateLimitThenOkRunner(fail_times=99, stderr="HTTP 503 Service Unavailable")
        with mock.patch("grasp.cosense_cli.subprocess.run", runner):
            with self.assertRaises(CosenseCliError) as ctx:
                client.read_page("https://scrapbox.io/p/A")
        self.assertEqual(ctx.exception.error_class, "transient-server-error")

    def test_non_rate_limit_error_is_not_retried(self):
        delays: list[float] = []
        client = CosenseCliClient(sleep=delays.append)

        def runner(command, check, text, capture_output):
            raise subprocess.CalledProcessError(1, command, output="", stderr="403 Forbidden: not logged in")

        with mock.patch("grasp.cosense_cli.subprocess.run", runner):
            with self.assertRaises(CosenseCliError) as ctx:
                client.read_page("https://scrapbox.io/p/A")
        self.assertEqual(ctx.exception.error_class, "permission")
        self.assertEqual(delays, [])  # no backoff for non-429 failures

    def test_max_retries_zero_disables_retry(self):
        delays: list[float] = []
        client = CosenseCliClient(max_retries=0, sleep=delays.append)
        runner = _RateLimitThenOkRunner(fail_times=99)
        with mock.patch("grasp.cosense_cli.subprocess.run", runner):
            with self.assertRaises(CosenseCliError) as ctx:
                client.read_page("https://scrapbox.io/p/A")
        self.assertEqual(ctx.exception.error_class, "rate-limited")
        self.assertEqual(runner.calls, 1)
        self.assertEqual(delays, [])

    def test_retry_after_hint_in_stderr_extends_the_wait(self):
        delays: list[float] = []
        client = CosenseCliClient(max_retries=3, base_delay_seconds=2.0, max_delay_seconds=60.0, sleep=delays.append)
        runner = _RateLimitThenOkRunner(fail_times=2, stderr="HTTP 429 Too Many Requests\nRetry-After: 30\n")
        with mock.patch("grasp.cosense_cli.subprocess.run", runner):
            client.read_page("https://scrapbox.io/p/A")
        self.assertEqual(delays, [30.0, 30.0])
        self.assertEqual([event["retry_after"] for event in client.retry_events], [30.0, 30.0])

    def test_retry_after_hint_never_shortens_backoff_and_is_capped(self):
        self.assertEqual(retry_after_seconds_from_text("retry-after: 1"), 1.0)
        client = CosenseCliClient(base_delay_seconds=8.0, max_delay_seconds=60.0, retry_after_max_seconds=100.0)
        self.assertEqual(client._retry_delay_seconds(0, 1.0), 8.0)
        self.assertEqual(client._retry_delay_seconds(0, 5000.0), 100.0)
        self.assertEqual(client._retry_delay_seconds(0, None), 8.0)

    def test_retry_after_is_read_from_stderr_only(self):
        delays: list[float] = []
        client = CosenseCliClient(max_retries=1, base_delay_seconds=2.0, sleep=delays.append)

        def runner(command, check, text, capture_output):
            if not delays:
                raise subprocess.CalledProcessError(1, command, output="retry-after: 999", stderr="HTTP 429 Too Many Requests")
            return subprocess.CompletedProcess(command, 0, stdout='{"ok": true}', stderr="")

        with mock.patch("grasp.cosense_cli.subprocess.run", runner):
            client.read_page("https://scrapbox.io/p/A")
        self.assertEqual(delays, [2.0])
        self.assertIsNone(retry_after_seconds_from_text("Retry-After: Wed, 21 Oct 2026 07:28:00 GMT"))


def _iso(seconds):
    return f"1970-01-01T09:{seconds // 60:02d}:{seconds % 60:02d}+09:00 (just now)"


class ResumableSyncClient:
    """Hosted project with four new pages (N1 newest .. N4 oldest) above local page B."""

    TITLES = ["N1", "N2", "N3", "N4"]

    def __init__(self, fail_on=None, error_class="rate-limited"):
        self.fail_on = set(fail_on or [])
        self.error_class = error_class
        self.read_titles = []
        self.retry_events = []

    def list_pages(self, project_url, *, sort, limit, skip):
        pages = [
            {"id": f"{index:024d}", "title": title, "updated": _iso(100 - index), "pin": 0, "linesCount": 2}
            for index, title in enumerate(self.TITLES, start=1)
        ]
        pages.append({"id": "bbbbbbbbbbbbbbbbbbbbbbbb", "title": "B", "updated": _iso(20), "pin": 0, "linesCount": 1})
        return {"pages": pages[skip:skip + limit]}

    def read_page(self, page_url):
        title = unquote(page_url.rsplit("/", 1)[1])
        self.read_titles.append(title)
        if title in self.fail_on:
            raise CosenseCliError(
                command=["cosense", "readPage", page_url],
                error_class=self.error_class,
                message="cosense CLI command failed",
                returncode=1,
                stderr="HTTP 429 Too Many Requests",
            )
        index = self.TITLES.index(title) + 1
        return {
            "id": f"{index:024d}",
            "title": title,
            "persistent": True,
            "created": _iso(1),
            "updated": _iso(100 - index),
            "lines": [
                {"text": title, "created": _iso(1), "updated": _iso(1), "user": {"id": "u"}},
                {"text": f"body of {title}", "created": _iso(1), "updated": _iso(1), "user": {"id": "u"}},
            ],
        }


class ResumableSyncTests(unittest.TestCase):
    def make_store(self, tmpdir):
        export_path = Path(tmpdir) / "export.json"
        store_path = Path(tmpdir) / "store.sqlite"
        export_path.write_text(json.dumps(FIXTURE), encoding="utf-8")
        import_export_to_sqlite(export_path, store_path)
        return store_path

    def test_recent_sync_fetches_oldest_change_first_and_commits_in_chunks(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SQLiteStore(self.make_store(tmpdir))
            client = ResumableSyncClient()
            try:
                with mock.patch.object(store, "upsert_cosense_pages", wraps=store.upsert_cosense_pages) as upsert:
                    result = sync_from_cosense(store, "https://scrapbox.io/fixture/", client=client, limit=10, commit_every=3)
                self.assertTrue(result["complete"])
                self.assertEqual(result["updated"], 4)
                self.assertEqual(result["fetch_order"], "oldest-first")
                self.assertEqual(result["stopped_at"]["title"], "B")
                self.assertEqual(client.read_titles, ["N4", "N3", "N2", "N1"])
                self.assertEqual([len(call.args[0]) for call in upsert.call_args_list], [3, 1])
                self.assertEqual(result["retries"], {"count": 0, "waited_seconds": 0, "by_class": {}})
                self.assertEqual(store.metadata()["last_sync_complete"], "true")
            finally:
                store.close()

    def test_interrupted_sync_keeps_committed_pages_and_next_run_resumes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = self.make_store(tmpdir)
            store = SQLiteStore(store_path)
            try:
                failing = ResumableSyncClient(fail_on={"N2"})
                result = sync_from_cosense(store, "https://scrapbox.io/fixture/", client=failing, limit=10, commit_every=50)
                self.assertFalse(result["complete"])
                self.assertEqual(result["updated"], 2)
                self.assertEqual(failing.read_titles, ["N4", "N3", "N2"])
                self.assertEqual(result["interrupted"]["title"], "N2")
                self.assertEqual(result["interrupted"]["error_class"], "rate-limited")
                self.assertEqual(result["interrupted"]["remaining"], 2)
                self.assertEqual(result["diagnostic"]["type"], "sync_interrupted")
                self.assertIsNotNone(store.resolve_page("N4"))
                self.assertIsNotNone(store.resolve_page("N3"))
                self.assertIsNone(store.resolve_page("N2"))
                self.assertEqual(store.metadata()["last_sync_complete"], "false")
                self.assertEqual(store.metadata()["last_sync_updated"], str(100 - 3))

                resumed = ResumableSyncClient()
                result = sync_from_cosense(store, "https://scrapbox.io/fixture/", client=resumed, limit=10)
                self.assertTrue(result["complete"])
                # N4 and N3 are already committed but newer than the point the import
                # verified, so the scan passes them and stops at B, the newest export page.
                self.assertEqual(result["stopped_at"]["title"], "B")
                self.assertEqual(resumed.read_titles, ["N2", "N1"])
                for title in ResumableSyncClient.TITLES:
                    self.assertIsNotNone(store.resolve_page(title))
            finally:
                store.close()

    def test_interrupted_full_reconcile_does_not_tombstone(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SQLiteStore(self.make_store(tmpdir), project="fixture")
            try:
                client = FullReconcileClient()
                original = client.read_page

                def failing_read(page_url):
                    if page_url.endswith("/C"):
                        raise CosenseCliError(command=["cosense"], error_class="transient-server-error", message="x")
                    return original(page_url)

                client.read_page = failing_read
                result = sync_from_cosense(
                    store, "https://scrapbox.io/fixture/", client=client, batch_size=1, full_reconcile=True, commit_every=1,
                )
                self.assertFalse(result["complete"])
                self.assertEqual(result["updated"], 1)
                self.assertEqual(result["tombstoned_pages"], [])
                self.assertIn("--full-reconcile", result["diagnostic"]["next_actions"][0])
                self.assertIsNotNone(store.resolve_page("B"))
                self.assertEqual(store.resolve_page("A Renamed").id, "aaaaaaaaaaaaaaaaaaaaaaaa")
            finally:
                store.close()

    def test_recent_retry_survives_ctrl_c_and_reordered_committed_page(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = self.make_store(tmpdir)
            store = SQLiteStore(store_path)
            client = ResumableSyncClient()
            read_page = client.read_page

            def edit_oldest_then_interrupt(url):
                if url.endswith("/N3"):
                    raise KeyboardInterrupt
                return {**read_page(url), "updated": _iso(180)}

            try:
                with mock.patch.object(client, "read_page", side_effect=edit_oldest_then_interrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        sync_from_cosense(store, "https://scrapbox.io/fixture/", client=client)
            finally:
                store.close()

            store = SQLiteStore(store_path)
            try:
                pages = client.list_pages("", sort="updated", limit=10, skip=0)["pages"]
                newest = {**pages.pop(3), "updated": _iso(180)}
                pages.insert(0, newest)

                def list_updated(url, *, sort, limit, skip):
                    return {"pages": pages[skip:skip + limit]}

                with mock.patch.object(client, "list_pages", side_effect=list_updated):
                    result = sync_from_cosense(store, "https://scrapbox.io/fixture/", client=client, batch_size=1)
                self.assertTrue(result["complete"])
                self.assertEqual(client.read_titles, ["N4", "N3", "N2", "N1"])
            finally:
                store.close()

    def test_recent_retry_preserves_unseen_pages_until_full_reconciliation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SQLiteStore(self.make_store(tmpdir))
            try:
                url = "https://scrapbox.io/fixture/"
                failed = sync_from_cosense(store, url, client=ResumableSyncClient(fail_on={"N2"}))
                self.assertFalse(failed["complete"])
                client = ResumableSyncClient()
                before = store.metadata()
                preview = sync_from_cosense(store, url, client=client, dry_run=True, limit=1)
                self.assertFalse(preview["complete"])
                self.assertEqual(store.metadata(), before)
                limited = sync_from_cosense(store, url, client=client, limit=1)
                self.assertEqual(limited["inspected"], 1)
                self.assertEqual(client.read_titles, ["N1"])
                self.assertFalse(limited["complete"])
                with mock.patch.object(client, "list_pages", return_value={"pages": [], "count": 0}):
                    missing = sync_from_cosense(store, url, client=client)
                    self.assertEqual(missing["diagnostic"]["type"], "recent_sync_pages_not_listed")
                    reconciled = sync_from_cosense(store, url, full_reconcile=True, client=client)
                    self.assertTrue(reconciled["complete"])
                    self.assertTrue(sync_from_cosense(store, url, client=client)["complete"])
            finally:
                store.close()

    def test_replacing_project_discards_its_old_sync_plan(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SQLiteStore(self.make_store(tmpdir))
            try:
                url = "https://scrapbox.io/fixture/"
                client = ResumableSyncClient(fail_on={"N2"})
                self.assertFalse(sync_from_cosense(store, url, client=client)["complete"])
                store.replace_project_with_cosense_pages("fixture", [])
                with mock.patch.object(client, "list_pages", return_value={"pages": [], "count": 0}):
                    self.assertTrue(sync_from_cosense(store, url, client=client)["complete"])
            finally:
                store.close()

    def test_commit_every_must_be_positive(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SQLiteStore(self.make_store(tmpdir))
            try:
                with self.assertRaisesRegex(ValueError, "commit-every"):
                    sync_from_cosense(store, "https://scrapbox.io/fixture/", client=ResumableSyncClient(), commit_every=0)
            finally:
                store.close()

    def test_cli_sync_exits_1_with_json_when_interrupted(self):
        from grasp import cli

        with tempfile.TemporaryDirectory() as tmpdir:
            store_path = self.make_store(tmpdir)
            failing = ResumableSyncClient(fail_on={"N4"})
            stdout = io.StringIO()
            with mock.patch.object(cli, "CosenseCliClient", lambda *args, **kwargs: failing), mock.patch("sys.stdout", stdout):
                code = cli.main(["--json", "--store", str(store_path), "sync", "https://scrapbox.io/fixture/", "--limit", "10"])
            self.assertEqual(code, 1)
            payload = json.loads(stdout.getvalue())
            self.assertFalse(payload["complete"])
            self.assertEqual(payload["updated"], 0)
            self.assertEqual(payload["diagnostic"]["type"], "sync_interrupted")


if __name__ == "__main__":
    unittest.main()
