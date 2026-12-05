"""User-visible page contents after syncing a Cosense mirror."""

from grasp.cosense_cli import CosenseCliError, refresh_page_from_cosense, sync_from_cosense
from test_cosense_cli import ManifestClient
from test_quint_identity_controls import IdentityFixture, hosted_page


PROJECT_URL = "https://scrapbox.io/fixture/"
TARGET_ID = "a" * 24
SOURCE_ID = "b" * 24


def client_for(*pages):
    manifest = [
        {
            "id": page["id"],
            "title": page["title"],
            "updated": page["updated"],
            "linesCount": len(page["lines"]),
            "descriptions": [line["text"] for line in page["lines"][1:2]],
        }
        for page in sorted(pages, key=lambda page: page["updated"], reverse=True)
    ]
    return ManifestClient(manifest, pages)


class RenameReviewTests(IdentityFixture):
    def test_resume_after_refreshing_the_renamed_target_keeps_failed_source(self):
        for initial_full, resume_full in ((False, False), (False, True), (True, True)):
            with self.subTest(initial_full=initial_full, resume_full=resume_full):
                self.seed(hosted_page(TARGET_ID, "Old", 1),
                          hosted_page(SOURCE_ID, "Source", 1, "Preview", "[Old]"))
                client = client_for(hosted_page(TARGET_ID, "New", 2),
                                    hosted_page(SOURCE_ID, "Source", 1, "Preview", "[New]"))
                client.read_errors["Source"] = CosenseCliError(
                    command=["readPage"], error_class="rate-limited", message="HTTP 429",
                )
                interrupted = sync_from_cosense(self.store, PROJECT_URL, client=client, full_reconcile=initial_full)
                self.assertFalse(interrupted["complete"])
                self.assertEqual(interrupted["interrupted"]["title"], "Source")

                client.read_errors.clear()
                refreshed = refresh_page_from_cosense(self.store, PROJECT_URL + "New", client=client)
                self.assertEqual(refreshed["action"], "upserted")
                result = sync_from_cosense(self.store, PROJECT_URL, client=client,
                                           full_reconcile=resume_full)
                self.assertTrue(result["complete"])
                self.assertEqual(self.store.read(page_id=SOURCE_ID)["lines"][-1]["text"], "[New]")

    def test_full_reconcile_uses_hosted_project_for_explicit_same_project_links(self):
        self.seed()
        outside_link = hosted_page("c" * 24, "Other", 1, "Preview", "[/my-mirror/Old]")
        self.store.replace_project_with_cosense_pages(
            "my-mirror", [
                hosted_page(TARGET_ID, "Old", 1),
                hosted_page(SOURCE_ID, "Source", 1, "Preview", "[/fixture/Old]"),
                outside_link,
            ],
            source_export="cosense:" + PROJECT_URL,
            acquisition_metadata={"project_url": PROJECT_URL, "coverage": "full-list"},
        )
        client = client_for(hosted_page(TARGET_ID, "New", 2),
                            hosted_page(SOURCE_ID, "Source", 1, "Preview", "[/fixture/New]"),
                            outside_link)
        result = self.reconcile_with(client)
        self.assertTrue(result["complete"])
        self.assertEqual(self.store.read(page_id=SOURCE_ID)["lines"][-1]["text"], "[/fixture/New]")
        self.assertNotIn(PROJECT_URL + "Other", client.read_urls)

    def test_differing_preview_does_not_replace_definitely_newer_saved_body(self):
        self.seed(hosted_page(SOURCE_ID, "Source", 400, "newer local copy"))
        client = client_for(hosted_page(SOURCE_ID, "Source", 120, "older hosted copy"))
        single = refresh_page_from_cosense(self.store, PROJECT_URL + "Source", client=client)
        self.assertEqual(single["action"], "local-newer-conflict")

        self.reconcile_with(client)
        page = self.store.read(page_id=SOURCE_ID)
        self.assertEqual((page["page"]["updated"], page["lines"][1]["text"]),
                         (400, "newer local copy"))
