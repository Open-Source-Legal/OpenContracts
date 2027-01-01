"""What only the creator may do is a change all the same, so a legal hold stops it.

A hold is a wall that leaves READ. ``roles.py::owned_rows`` and ``authored`` ask for it.
The last class is about two ways past a wall that forbids reading.
"""

from typing import cast

from django.contrib.auth.models import AnonymousUser
from django.test import override_settings
from walls import barriers

from opencontractserver.annotations.models import (
    TOKEN_LABEL,
    AnnotationLabel,
    StructuralAnnotationSet,
)
from opencontractserver.conversations.models import CorpusModerator
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionTrigger,
)
from opencontractserver.corpuses.services import CorpusDocumentService, CorpusService
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Extract, Fieldset
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_private_names import NamesTestCase
from opencontractserver.types.dicts import StructuralAnnotationSetExport
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.import_v2 import import_structural_annotation_set
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)
from opencontractserver.worker_uploads.models import WorkerAccount
from opencontractserver.worker_uploads.services import CorpusAccessTokenService

enforced = override_settings(WALLS_ENFORCE_WALLS=True)


@enforced
class CreatorOnlyActionTests(NamesTestCase):
    def hold(self, *permissions, around=None):
        around = around or self.corpus
        wall = barriers.hold("Litigation", objects=[around], permissions=permissions)
        self.assertTrue(around.user_can(self.owner, P.READ))
        return wall

    def test_who_moderates_a_corpus(self):
        """It takes PERMISSION, and stops at a hold that names UPDATE alone."""
        User.objects.filter(pk=self.colleague.pk).update(is_profile_public=True)
        names = {"corpus": self.gid(self.corpus), "user": self.gid(self.colleague)}

        def run(mutation, powers=""):
            data = execute_as(
                self.owner,
                f"""mutation ($corpus: String!, $user: String!) {{
                    {mutation}(corpusId: $corpus, userId: $user {powers}) {{ ok message }}
                }}""",
                **names,
            )
            return data[mutation]["ok"], data[mutation]["message"]

        def appointed():
            rows = CorpusModerator.objects.filter(corpus=self.corpus)
            return [row.permissions for row in rows]

        lock, pin = ', permissions: ["lock_threads"]', ', permissions: ["pin_threads"]'
        for permission in ("corpuses.update_corpus", "corpuses.permission_corpus"):
            with self.subTest(hold=permission):
                hold = self.hold(permission)
                refused = (False, "Corpus not found")
                self.assertEqual(run("addModerator", lock), refused)
                self.assertEqual(appointed(), [])
                hold.delete()
                self.assertTrue(run("addModerator", lock)[0])

                hold = self.hold(permission)
                (moderator,) = CorpusModerator.objects.filter(corpus=self.corpus)
                self.assertFalse(moderator.user_can(self.owner, P.UPDATE))
                self.assertTrue(moderator.user_can(self.owner, P.READ))
                self.assertEqual(run("updateModeratorPermissions", pin), refused)
                self.assertEqual(run("removeModerator"), refused)
                self.assertEqual(appointed(), [["lock_threads"]])
                hold.delete()
                self.assertTrue(run("updateModeratorPermissions", pin)[0])
                self.assertEqual(appointed(), [["pin_threads"]])
                self.assertTrue(run("removeModerator")[0])

    def test_upload_tokens(self):
        """None is issued. One that exists can still be taken back."""
        account = WorkerAccount.create_with_user(name="scanner", creator=self.owner)
        admin = User.objects.create_superuser("site-admin", password="x")

        def issue(user):
            return CorpusAccessTokenService.create_token(
                user, worker_account_id=account.pk, corpus_id=self.corpus.pk
            )

        token, _ = issue(self.owner).value
        self.hold("corpuses.update_corpus")
        for user in (self.owner, admin):
            self.assertFalse(issue(user).ok)
        self.assertTrue(
            CorpusAccessTokenService.list_for_corpus(self.owner, self.corpus.pk).ok
        )
        self.assertTrue(CorpusAccessTokenService.revoke_token(self.owner, token.pk).ok)

    def test_a_corpus_action(self):
        action = CorpusAction.objects.create(
            name="Review",
            corpus=self.corpus,
            creator=self.owner,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            task_instructions="Look",
        )

        def rename(name):
            data = execute_as(
                self.owner,
                """mutation ($id: ID!, $name: String) {
                    updateCorpusAction(id: $id, name: $name) { ok }
                }""",
                id=self.gid(action),
                name=name,
            )
            action.refresh_from_db()
            return data["updateCorpusAction"]["ok"], action.name

        hold = self.hold("corpuses.update_corpusaction", around=action)
        self.assertEqual(rename("Changed"), (False, "Review"))
        hold.delete()
        self.assertEqual(rename("Changed"), (True, "Changed"))

    def test_deleting_a_label(self):
        label = AnnotationLabel.objects.create(
            text="Risk", label_type=TOKEN_LABEL, creator=self.owner
        )

        def delete():
            data = execute_as(
                self.owner,
                "mutation ($id: String!) { deleteAnnotationLabel(id: $id) { ok } }",
                id=self.gid(label),
            )
            return data["deleteAnnotationLabel"]["ok"]

        hold = self.hold("annotations.remove_annotationlabel", around=label)
        self.assertFalse(delete())
        hold.delete()
        self.assertTrue(delete())

    def test_the_description_of_a_corpus(self):
        def write():
            query = """
                mutation ($id: ID!) {
                    updateCorpusDescription(corpusId: $id, newContent: "# Lease") { ok }
                }
            """
            result = execute_as(self.owner, query, id=self.gid(self.corpus))
            return result["updateCorpusDescription"]["ok"]

        hold = self.hold("corpuses.update_corpus")
        self.assertFalse(write())
        self.assertFalse(
            CorpusDocumentService.get_corpus_caml_articles(
                self.owner, self.corpus
            ).exists()
        )
        hold.delete()
        self.assertTrue(write())

    def test_the_article_of_a_corpus(self):
        """The corpus may change, and the article may not."""

        def write(text):
            return CorpusService.update_description(self.owner, self.corpus, text)

        self.assertTrue(write("# First").ok)
        article = CorpusDocumentService.get_corpus_caml_articles(
            self.owner, self.corpus
        ).get()
        walls = (
            lambda: self.hold("documents.update_document", around=article),
            lambda: barriers.screen("Conflict", [self.owner], [article]),
        )
        for put_up in walls:
            wall = put_up()
            self.assertIn("permission", write("# Second").error)
            wall.delete()
        self.assertTrue(write("# Second").ok)


@enforced
class PastTheWallTests(NamesTestCase):
    def test_an_archive_does_not_fetch_the_text_of_a_walled_document(self):
        """READ on the corpus opens parser output, but not behind the document's wall."""
        source = Document.objects.create(
            title="Memo",
            creator=self.owner,
            structural_annotation_set=StructuralAnnotationSet.objects.create(
                content_hash="memo", creator=self.owner
            ),
        )
        memo = self.corpus.add_document(document=source, user=self.owner)[0]
        kept = memo.structural_annotation_set
        assert kept is not None
        grant(self.colleague, self.corpus, [P.READ])
        archive = cast(
            StructuralAnnotationSetExport, {"content_hash": kept.content_hash}
        )

        def found():
            return import_structural_annotation_set(archive, {}, self.colleague)

        self.assertEqual(found(), kept)
        wall = barriers.screen("Conflict", [self.colleague], [memo])
        self.assertNotEqual(found(), kept)
        wall.delete()
        self.assertEqual(found(), kept)

    def test_a_link_preview_does_not_name_a_walled_extract(self):
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        extract = Extract.objects.create(
            name="Settlement figures",
            corpus=self.corpus,
            creator=self.owner,
            fieldset=Fieldset.objects.create(name="Figures", creator=self.owner),
            is_public=True,
        )

        def preview():
            data = execute_as(
                AnonymousUser(),
                """query ($id: String!) {
                    ogExtractMetadata(extractId: $id) { name corpusTitle }
                }""",
                id=self.gid(extract),
            )
            return data["ogExtractMetadata"]

        shown = {"name": "Settlement figures", "corpusTitle": "Matter"}
        self.assertEqual(preview(), shown)
        wall = barriers.restrict("Team only", [self.owner], [extract])
        self.assertIsNone(preview())
        wall.delete()
        self.assertEqual(preview(), shown)
