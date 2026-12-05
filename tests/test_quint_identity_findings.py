"""Rename outcomes expected after a successful full reconcile (Issue #109)."""

from test_quint_identity_controls import IdentityFixture, RenameBeforeReadClient, hosted_page


class RenameTests(IdentityFixture):
    def test_reconcile_updates_text_and_backlinks_after_hosted_link_rewrite(self):
        target_id, source_id = "a" * 24, "b" * 24
        self.seed(hosted_page(target_id, "Old", 1), hosted_page(source_id, "Source", 1, "[Old]"))
        # Hosted rename rewrites the source link without editing Source's timestamps or line count.
        result = self.reconcile(
            hosted_page(target_id, "New", 2), hosted_page(source_id, "Source", 1, "[New]"),
        )
        self.assertTrue(result["complete"])
        self.assertEqual(self.store.resolve_page("Old").id, target_id)
        source = self.store.read(page_id=source_id)
        backlinks = self.store.read(page_id=target_id)["backlinks"]
        self.assertEqual([edge["target_title"] for edge in backlinks], ["New"])
        self.assertEqual(
            (source["lines"][1]["text"], [edge["target_handle"] for edge in backlinks]),
            ("[New]", ["New"]),
        )

    def test_reconcile_updates_display_spelling_in_the_same_timestamp(self):
        page_id = "a" * 24
        self.seed(hosted_page(page_id, "Straße", 1))
        result = self.reconcile(hosted_page(page_id, "Strasse", 1))
        self.assertTrue(result["complete"])
        page = self.store.read(page_id=page_id)
        self.assertEqual((page["page"]["title"], page["lines"][0]["text"]), ("Strasse", "Strasse"))

    def check_listed_id_after_rename(self, old_url_reply):
        self.seed()
        client = RenameBeforeReadClient(old_url_reply)
        result = self.reconcile_with(client)
        self.assertTrue(client.renamed)
        # The original ID exists in every hosted snapshot, including the instant
        # before the replacement was created. An interrupted run may still lack it.
        if result["complete"]:
            self.assertIn(client.original_id, self.store.cosense_project_page_manifest())

    def test_nonpersistent_old_url_does_not_complete_with_listed_id_missing(self):
        self.check_listed_id_after_rename("nonpersistent")

    def test_reused_title_does_not_commit_other_id_as_the_listed_page(self):
        self.check_listed_id_after_rename("replacement")
