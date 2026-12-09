import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from grasp.cli import main
from grasp.sqlite_store import SQLiteStore, import_export_to_sqlite, import_markdown_folder_to_sqlite


WINDOW = ["--since", "1970-01-01T09:01:40+09:00", "--until", "1970-01-01T00:03:20Z"]


class StreamTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "test.sqlite"
        self.project_environment = patch.dict(os.environ, {"GRASP_PROJECT": ""})
        self.project_environment.start()
        os.environ.pop("GRASP_PROJECT")
        self.addCleanup(self.project_environment.stop)

    def import_project(self, alias, pages):
        path = self.root / "export.json"
        path.write_text(json.dumps({"name": "source-example", "pages": pages}), encoding="utf-8")
        return import_export_to_sqlite(path, self.store, project_name=alias)

    def invoke(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            try:
                code = main(["--store", str(self.store), *args])
            except SystemExit as exc:
                code = exc.code
        return code, output.getvalue(), errors.getvalue()

    def read(self, *options):
        code, output, errors = self.invoke("stream", *WINDOW, "--json", *options)
        self.assertEqual(code, 0, errors)
        return json.loads(output)

    def test_window_page_ranking_limits_and_line_order(self):
        imported = self.import_project("notes-local", [{
            "id": "source-page", "title": "First", "updated": 900,
            "lines": [
                {"text": "boundary line", "id": "line-start", "updated": 100},
                {"text": "newest line", "id": "line-new", "updated": 190},
                {"text": "other line", "id": "line-other", "created": 90, "updated": 180, "userId": "sample-user"},
                {"text": "excluded line", "updated": 200},
                "unknown date",
            ],
        }])
        self.import_project("lab-local", [{
            "id": "source-page", "title": "Same ID", "lines": [{"text": "second project", "updated": 110}],
        }])
        result = self.read("--project", "notes-local", "--project", "lab-local", "--project", "lab-local",
                           "--limit", "1", "--lines-per-page", "2", "--seen-through", "1970-01-01T00:03:00Z",
                           "--opened-at", "1970-01-01T00:03:00Z")
        self.assertEqual((result["since_inclusive"], result["until_exclusive"]), (100, 200))
        self.assertEqual([project["name"] for project in result["projects"]], ["lab-local", "notes-local"])
        self.assertEqual(result["projects"][1]["local_imported_at"], imported["imported_at"])
        self.assertTrue(result["more_pages"])
        page, = result["pages"]
        self.assertEqual((page["project"], page["page_id"], page["latest_line_update"], page["matching_lines"]),
                         ("notes-local", "source-page", 190, 3))
        newest, other = page["lines"]
        self.assertEqual((newest["local_line_id"], newest["external_line_id"]), ("source-page:1", "line-new"))
        self.assertEqual((other["created"], other["user_id"]), (90, "sample-user"))
        self.assertEqual([line["telomere"]["state"] for line in page["lines"]], ["updated_after_open", "read"])

        all_pages = self.read()["pages"]
        self.assertEqual([page["project"] for page in all_pages], ["notes-local", "lab-local"])
        self.assertEqual(all_pages[0]["lines"][0]["updated"], 100)
        self.assertIsNone(all_pages[1]["lines"][0]["external_line_id"])

    def test_project_selection_empty_results_and_unsupported_sources(self):
        self.import_project("notes-local", [])
        self.import_project("lab-local", [])
        wiki = self.root / "markdown"
        wiki.mkdir()
        (wiki / "page.md").write_text("# Markdown", encoding="utf-8")
        import_markdown_folder_to_sqlite(wiki, self.store, project_name="markdown-local")
        with patch.dict(os.environ, {"GRASP_PROJECT": ""}):
            self.assertEqual([item["name"] for item in self.read()["projects"]], ["lab-local", "notes-local"])
        with patch.dict(os.environ, {"GRASP_PROJECT": "notes-local"}):
            self.assertEqual([item["name"] for item in self.read()["projects"]], ["notes-local"])
            explicit = self.read("--project", "lab-local")
            self.assertEqual([item["name"] for item in explicit["projects"]], ["lab-local"])
            self.assertEqual(explicit["pages"], [])
            self.assertFalse(explicit["more_pages"])
            code, output, errors = self.invoke("--project", "lab-local", "stream", *WINDOW)
            self.assertEqual(code, 0, errors)
            self.assertIn("pages: 0", output)
        for alias, message in (("missing", "unknown project"), ("markdown-local", "requires Cosense")):
            code, output, errors = self.invoke("stream", *WINDOW, "--project", alias)
            self.assertEqual((code, output), (2, ""))
            self.assertIn(message, errors)

    def test_no_write_or_recovery_even_with_global_refresh_and_hydration(self):
        self.import_project("notes-local", [{
            "id": "source-page", "title": "Page", "lines": [{"text": "example", "updated": 150}],
        }])
        with patch.dict(os.environ, {"GRASP_READ_REFRESH": "1", "GRASP_IDLE_HYDRATE_SECONDS": "3"}), \
                patch("grasp.cli.recover_store_from_import_cache") as recover, \
                patch("grasp.cli.attach_idle_hydration") as hydrate, \
                patch("grasp.cli.refresh_page_from_cosense") as refresh:
            before = self.store.read_bytes()
            code, output, errors = self.invoke("stream", *WINDOW, "--full-ids")
            self.assertEqual(code, 0, errors)
            self.assertIn("source-page:0 example", output)
            self.assertEqual(self.store.read_bytes(), before)
            with sqlite3.connect(self.store) as connection:
                connection.execute("UPDATE metadata SET value = 'old' WHERE key = 'schema_version'")
            old = self.store.read_bytes()
            code, output, errors = self.invoke("stream", *WINDOW)
            self.assertEqual((code, output), (2, ""))
            self.assertIn("requires a supported-schema store", errors)
            self.assertEqual(self.store.read_bytes(), old)
            for method in (recover, hydrate, refresh):
                method.assert_not_called()

    def test_reads_committed_wal_content_without_checkpointing(self):
        self.import_project("notes-local", [{
            "id": "source-page", "title": "Page", "lines": [{"text": "old", "updated": 95}],
        }])
        with contextlib.closing(sqlite3.connect(self.store)) as writer:
            writer.execute("PRAGMA journal_mode = WAL")
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            writer.execute("UPDATE lines SET text = 'new', updated = 150")
            writer.commit()
            before = self.store.read_bytes()
            wal = self.store.with_suffix(".sqlite-wal")
            wal_before = wal.read_bytes()
            result = self.read()
            self.assertEqual(result["pages"][0]["lines"][0]["text"], "new")
            self.assertEqual(self.store.read_bytes(), before)
            self.assertEqual(wal.read_bytes(), wal_before)

    def test_reports_each_source_without_inferring_current_coverage(self):
        self.import_project("export-alias", [])
        self.import_project("other-alias", [])
        with contextlib.closing(sqlite3.connect(self.store)) as connection, connection:
            connection.execute("UPDATE projects SET exported = 50 WHERE name = 'export-alias'")
            connection.execute(
                "INSERT INTO metadata (key, value) VALUES (?, ?)",
                ("project.export-alias.acquisition", '{"coverage":"partial","project_url":"ignored"}'),
            )
        store = SQLiteStore(self.store)
        self.addCleanup(store.close)
        source = "https://example.invalid/remote-project"
        for alias, coverage in (("sample-alias", "partial"), ("copy-alias", "full-list")):
            store.replace_project_with_cosense_pages(alias, [], source_export=f"cosense:{source}",
                acquisition_metadata={"project_url": source, "coverage": coverage, "acquired_at": 150,
                                      "criteria": {"searches": ["hidden fixture"]}})
        store.replace_project_with_cosense_pages("stale-alias", [], source_export=f"cosense:{source}",
            acquisition_metadata={"project_url": "https://example.invalid/elsewhere",
                                  "coverage": "full-list", "acquired_at": 150})
        result = self.read()
        by_name = {project["name"]: project["source"] for project in result["projects"]}
        self.assertEqual(by_name["export-alias"], {"kind": "export", "exported_at": 50, "acquisition": None})
        self.assertEqual(by_name["sample-alias"]["acquisition"], {"acquired_at": 150, "coverage": "partial"})
        self.assertEqual(by_name["copy-alias"]["acquisition"], {"acquired_at": 150, "coverage": "full-list"})
        self.assertIsNone(by_name["stale-alias"]["acquisition"])
        self.assertNotIn("example.invalid", json.dumps(result))
        self.assertNotIn("hidden fixture", json.dumps(result))

    def test_schema_13_reads_stable_local_line_ids_without_rebuilding(self):
        with contextlib.closing(sqlite3.connect(self.store)) as connection:
            connection.executescript("""
                CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT);
                INSERT INTO metadata VALUES ('schema_version', '13'), ('project.local.source_type', 'cosense');
                CREATE TABLE projects(name TEXT PRIMARY KEY, source_export TEXT NOT NULL, exported INTEGER,
                                      imported_at INTEGER, pages INTEGER, lines INTEGER);
                INSERT INTO projects VALUES ('local', 'example.json', 175, 180, 1, 1);
                CREATE TABLE pages(project TEXT, id TEXT, title TEXT, PRIMARY KEY(project, id));
                INSERT INTO pages VALUES ('local', 'page-id', 'Page');
                CREATE TABLE lines(project TEXT, line_id TEXT, line_index INTEGER, page_id TEXT, text TEXT,
                                   created INTEGER, updated INTEGER, user_id TEXT, PRIMARY KEY(project, line_id));
                INSERT INTO lines VALUES ('local', 'page-id:0', 0, 'page-id', 'Text', 100, 150, NULL);
            """)
        before = self.store.read_bytes()
        with patch("grasp.cli.recover_store_from_import_cache") as recover:
            result = self.read()
        recover.assert_not_called()
        self.assertEqual(result["store_schema_version"], "13")
        line, = result["pages"][0]["lines"]
        self.assertEqual(line["local_line_id"], "page-id:0")
        self.assertIsNone(line["external_line_id"])
        self.assertEqual(self.store.read_bytes(), before)

    def test_invalid_arguments_and_missing_store(self):
        code, output, errors = self.invoke("stream", *WINDOW)
        self.assertEqual((code, output), (2, ""))
        self.assertIn("store does not exist", errors)
        self.assertFalse(self.store.exists())
        self.import_project("notes-local", [])
        for options in (
            ["--since", "1970-01-01T00:01:40"],
            [*WINDOW, "--since", "1970-01-01T00:03:20Z"],
            [*WINDOW, "--seen-through", "1970-01-01T00:03:21Z"],
            [*WINDOW, "--limit", "0"],
            [*WINDOW, "--lines-per-page", "99999999999999"],
        ):
            code, output, errors = self.invoke("stream", *options)
            self.assertEqual((code, output), (2, ""))
            self.assertTrue(errors)


if __name__ == "__main__":
    unittest.main()
