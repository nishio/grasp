import io
import json
from contextlib import redirect_stdout
from unittest import mock

from grasp import cli
from test_quint_identity_controls import IdentityFixture, ManifestClient, hosted_page


class SyncResponseReviewTests(IdentityFixture):
    def sync_cli(self, client, *options):
        output = io.StringIO()
        with mock.patch.object(cli, "CosenseCliClient", return_value=client), redirect_stdout(output):
            code = cli.main([
                "--json", "--store", str(self.store.path), "--project", "fixture",
                "sync", "https://scrapbox.io/fixture/", *options,
            ])
        return code, json.loads(output.getvalue())

    def test_recent_sync_reports_an_unreadable_page_list(self):
        self.seed()
        client = ManifestClient([hosted_page("a" * 24, "A", 2, "new page")])
        with mock.patch.object(client, "list_pages", return_value={"count": 1}):
            code, result = self.sync_cli(client)
        self.assertNotEqual((code, result["complete"]), (0, True),
                            "the CLI reported success without receiving the page list")

    def test_missing_lines_in_a_body_response_preserves_the_saved_text(self):
        page_id = "a" * 24
        self.seed(hosted_page(page_id, "A", 1, "saved text"))
        newer = hosted_page(page_id, "A", 2, "new text")
        client = ManifestClient([newer])
        # Listing reports two lines. readPage replies with metadata only.
        with mock.patch.object(client, "read_page",
                               return_value={k: v for k, v in newer.items() if k != "lines"}):
            code, result = self.sync_cli(client, "--full-reconcile")
        saved = self.store.read(page_id=page_id)
        self.assertEqual([line["text"] for line in saved["lines"]], ["A", "saved text"],
                         f"exit={code}, complete={result['complete']}, updated={result['updated']}")
