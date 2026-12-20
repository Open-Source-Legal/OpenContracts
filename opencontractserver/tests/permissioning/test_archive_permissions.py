"""Archive contents and references use the importing or exporting user's rights."""

import io
import logging
import zipfile
from typing import cast

from django.core.files.base import ContentFile
from django.test import TestCase
from django.utils import timezone

from opencontractserver.annotations.models import LabelSet, StructuralAnnotationSet
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    MessageVote,
)
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionExecution,
    CorpusActionTrigger,
    TemporaryFileHandle,
)
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.extracts.models import Fieldset
from opencontractserver.tasks.import_tasks import (
    create_relationships_from_parsed,
    import_zip_with_folder_structure,
)
from opencontractserver.types.dicts import StructuralAnnotationSetExport
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.export_v2 import (
    package_action_trail,
    package_conversations,
    package_document_paths,
)
from opencontractserver.utils.import_v2 import (
    import_conversations,
    import_structural_annotation_set,
)
from opencontractserver.utils.packaging import (
    package_corpus_for_export,
    package_label_set_for_export,
    unpack_corpus_from_export,
)
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)
from opencontractserver.utils.relationship_file_parser import ParsedRelationship


class ArchivePermissions(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            username="owner", email="private@example.com"
        )
        self.editor = User.objects.create_user(username="editor")
        self.corpus = Corpus.objects.create(
            title="Existing",
            creator=self.owner,
            label_set=LabelSet.objects.create(
                title="Private vocabulary", creator=self.owner
            ),
        )
        self.doc = Document.objects.create(title="Current", creator=self.owner)
        DocumentPath.objects.create(
            document=self.doc,
            corpus=self.corpus,
            path="/current",
            version_number=1,
            creator=self.owner,
        )
        grant(self.editor, self.corpus, [P.READ, P.CREATE, P.UPDATE])

    def test_reimport_preserves_existing_grants_and_rechecks_create(self):
        data = package_corpus_for_export(self.corpus, user=self.editor)
        assert data is not None
        data["title"] = "Replacement"
        labels = LabelSet.objects.create(title="New", creator=self.editor)

        def replace():
            return unpack_corpus_from_export(
                data, self.editor, labels.pk, self.corpus.pk
            )

        grant(self.editor, self.corpus, [P.READ, P.UPDATE])
        self.assertIsNone(replace())
        self.corpus.refresh_from_db()
        self.assertEqual(self.corpus.title, "Existing")
        grant(self.editor, self.corpus, [P.READ, P.UPDATE, P.CREATE])
        self.assertIsNotNone(replace())
        self.corpus.refresh_from_db()
        self.assertEqual(self.corpus.title, "Replacement")
        for action in [P.PERMISSION, P.DELETE, P.PUBLISH]:
            self.assertFalse(self.corpus.user_can(self.editor, action))

    def test_history_and_labelset_details_do_not_inherit_corpus_access(self):
        DocumentPath.objects.create(
            document=self.doc,
            corpus=self.corpus,
            path="/trashed",
            version_number=1,
            creator=self.owner,
            is_deleted=True,
        )
        paths = package_document_paths(self.corpus, user=self.editor)
        self.assertEqual([p["path"] for p in paths], ["/current"])
        grant(self.editor, self.doc, [P.READ])
        self.assertEqual(len(package_document_paths(self.corpus, user=self.editor)), 2)
        data = package_corpus_for_export(self.corpus, user=self.editor)
        labels = package_label_set_for_export(self.corpus, user=self.editor)
        assert data is not None and labels is not None
        self.assertEqual(data["label_set"], "")
        self.assertNotEqual(data["creator"], self.owner.email)
        self.assertNotEqual(labels["title"], self.corpus.label_set.title)

    def test_action_trail_uses_visible_rows_for_entries_and_totals(self):
        action = CorpusAction.objects.create(
            name="Private",
            creator=self.owner,
            corpus=self.corpus,
            fieldset=Fieldset.objects.create(name="Schema", creator=self.owner),
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
        )
        execution = CorpusActionExecution.objects.create(
            corpus_action=action,
            document=self.doc,
            corpus=self.corpus,
            creator=self.owner,
            action_type=CorpusActionExecution.ActionType.FIELDSET,
            queued_at=timezone.now(),
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
        )
        result = package_action_trail(self.corpus, user=self.editor)
        self.assertFalse(result["actions"])
        self.assertFalse(result["executions"])
        self.assertEqual(result["stats"]["total_executions"], 0)
        grant(self.editor, action, [P.READ])
        grant(self.editor, execution, [P.READ])
        self.assertFalse(package_action_trail(self.corpus, user=self.editor)["actions"])
        assert action.fieldset is not None
        grant(self.editor, action.fieldset, [P.READ])
        self.assertFalse(
            package_action_trail(self.corpus, user=self.editor)["executions"]
        )
        grant(self.editor, self.doc, [P.READ])
        result = package_action_trail(self.corpus, user=self.editor)
        self.assertEqual(len(result["executions"]), 1)
        self.assertEqual(result["stats"]["total_executions"], 1)

    def test_archive_email_cannot_assign_a_local_author(self):
        claim = {"creator_email": self.owner.email}
        import_conversations(
            [{"id": "c", **claim}],
            [{"id": "m", "conversation_id": "c", "content": "hello", **claim}],
            [{"message_id": "m", **claim}],
            self.corpus,
            self.editor,
        )
        conversation = Conversation.objects.get(chat_with_corpus=self.corpus)
        message = ChatMessage.objects.get(conversation=conversation)
        vote = MessageVote.objects.get(message=message)
        for obj in (conversation, message, vote):
            self.assertEqual(obj.creator_id, self.editor.pk)
        message.delete()
        _, messages, votes = package_conversations(self.corpus, user=self.editor)
        self.assertFalse(messages)
        self.assertFalse(votes)

    def test_archive_key_cannot_attach_a_private_structural_set(self):
        private = StructuralAnnotationSet.objects.create(
            content_hash="local-structure", creator=self.owner
        )
        self.doc.structural_annotation_set = private
        self.doc.save(update_fields=["structural_annotation_set"])
        data = cast(
            StructuralAnnotationSetExport, {"content_hash": private.content_hash}
        )
        grant(self.editor, self.corpus, [])
        imported = import_structural_annotation_set(data, {}, self.editor)
        assert imported is not None
        self.assertNotEqual(imported.pk, private.pk)
        grant(self.editor, self.corpus, [P.READ])
        self.assertEqual(
            import_structural_annotation_set(data, {}, self.editor), private
        )

    def test_csv_needs_both_document_grants_before_creating_labels(self):
        other = Document.objects.create(title="Other", creator=self.editor)
        DocumentPath.objects.create(
            document=other,
            corpus=self.corpus,
            path="/other",
            version_number=1,
            creator=self.editor,
        )
        grant(self.editor, self.corpus.label_set, [P.READ, P.UPDATE])

        def link():
            return create_relationships_from_parsed(
                self.corpus,
                self.editor,
                {"/current": self.doc, "/other": other},
                [
                    ParsedRelationship(
                        source_path="/current", target_path="/other", label="Cites"
                    )
                ],
                logging.getLogger(__name__),
            )["relationships_created"]

        grant(self.editor, self.doc, [P.READ])
        self.assertEqual(link(), 0)
        self.assertFalse(self.corpus.label_set.annotation_labels.exists())
        grant(self.editor, self.doc, [P.READ, P.CREATE])
        self.assertEqual(link(), 1)

    def test_queued_zip_needs_create_before_importing_relationships(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("folder/new.txt", "new document")
            archive.writestr(
                "relationships.csv",
                "source_path,relationship_label,target_path,notes\nfolder/new.txt,Cites,current,\n",
            )
        handle = TemporaryFileHandle.objects.create(
            file=ContentFile(data.getvalue(), name="test.zip")
        )
        grant(self.editor, self.corpus, [P.READ, P.UPDATE])
        result = import_zip_with_folder_structure.run(
            temporary_file_handle_id=handle.pk,
            user_id=self.editor.pk,
            job_id="queued",
            corpus_id=self.corpus.pk,
        )
        self.assertFalse(result["success"])
        self.assertIn("Permission denied for annotated import.", result["errors"])
        self.assertFalse(self.corpus.folders.exists())
        self.assertEqual(DocumentPath.objects.filter(corpus=self.corpus).count(), 1)
