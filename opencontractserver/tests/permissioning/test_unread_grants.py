"""Grants are stored for the models whose rule reads them, and for no others."""

from io import StringIO
from unittest.mock import patch

from django.apps import apps
from django.contrib import admin
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import transaction
from walls.admin import GuardedModelAdmin as WallsGuardedModelAdmin
from walls.models import GroupObjectPermission, UserObjectPermission
from walls.shortcuts import assign_perm

from opencontractserver.annotations.models import (
    DOC_TYPE_LABEL,
    RELATIONSHIP_LABEL,
    TOKEN_LABEL,
    AnnotationLabel,
    Relationship,
)
from opencontractserver.shared.admin import GuardedModelAdmin
from opencontractserver.shared.services.authorization.actions import VERBS
from opencontractserver.shared.services.authorization.explain import explain_access
from opencontractserver.shared.services.authorization.policies import (
    POLICIES,
    can,
    takes_grants,
)
from opencontractserver.shared.services.authorization.standard import grant_table
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_policies import PolicyCase
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.importing import (
    import_doc_annotations,
    import_relationships,
)
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

COMMAND = "opencontractserver.users.management.commands.remove_unread_grants"


def grant_everything(user, row) -> None:
    """Straight into the tables, as ``set_permissions_for_obj_to_user`` used to."""
    names = [f"{verb}_{row._meta.model_name}" for verb in VERBS.values()]
    known = Permission.objects.filter(codename__in=names)  # Not every model has all.
    for name in known.values_list("codename", flat=True):
        assign_perm(name, user, row)


def unread_rows() -> int:
    """Those in the generic tables. Only what takes grants has tables of its own."""
    return UserObjectPermission.objects.count() + GroupObjectPermission.objects.count()


class UnreadGrantTests(PolicyCase):
    def rights(self, label) -> set[tuple[str, P]]:
        """What two people without any part in the row may do with it."""
        old = self.rows[label]
        row = type(old)._base_manager.get(pk=old.pk)
        return {
            (name, action)
            for name in ("colleague", "stranger")
            for action in VERBS
            if can(getattr(self, name), row, action)
        }

    def test_the_table_says_which_grants_count(self):
        """Give both every right on one row at a time, and see whether it matters."""
        sources = [self.rows["extracts.extract"], self.rows["analyzer.analysis"]]
        for source in (*self.documents, *sources):  # So that only the row is closed.
            set_permissions_for_obj_to_user(self.colleague, source, [P.READ])
        counting = set()
        for label, row in self.rows.items():
            before = self.rights(label)
            with transaction.atomic():
                for user in (self.colleague, self.stranger):
                    grant_everything(user, row)
                if self.rights(label) != before:
                    counting.add(label)
                transaction.set_rollback(True)
        expected = {
            label for label, row in self.rows.items() if takes_grants(type(row))
        }
        self.assertEqual(counting, expected)

    def test_only_models_with_a_rule_have_grant_tables(self):
        """``test_the_table_says_which_grants_count`` looks at no others."""
        for model in apps.get_models():
            if grant_table(model) is not None:
                self.assertIn(model._meta.label_lower, POLICIES)

    def test_the_admin_site_offers_grants_only_where_they_count(self):
        for model, page in admin.site._registry.items():
            if isinstance(page, WallsGuardedModelAdmin):
                with self.subTest(model=model._meta.label):
                    self.assertIsInstance(page, GuardedModelAdmin)
                    self.assertTrue(takes_grants(model))

    def stored(self, row) -> int:
        """How many grants there are on ``row``, in its own table and the generic one."""
        table = grant_table(type(row))
        own = table.objects.filter(content_object=row).count() if table else 0
        generic = UserObjectPermission.objects.filter(
            content_type=ContentType.objects.get_for_model(row), object_pk=str(row.pk)
        )
        return own + generic.count()

    def test_only_what_takes_grants_gets_any(self):
        for label, row in self.rows.items():
            with self.subTest(label), transaction.atomic():
                before = self.stored(row)
                set_permissions_for_obj_to_user(self.stranger, row, [P.READ])
                self.assertEqual(self.stored(row) > before, takes_grants(type(row)))
                transaction.set_rollback(True)

    def test_people_see_their_rights_on_what_takes_no_grants(self):
        """``myPermissions`` finds nothing stored there."""
        ids = {
            "document": to_global_id("DocumentType", self.documents[0].pk),
            "corpus": to_global_id("CorpusType", self.corpus.pk),
        }
        for source in (self.corpus, self.documents[0]):
            set_permissions_for_obj_to_user(self.stranger, source, [P.READ])
        created = execute_as(
            self.owner,
            """mutation ($document: ID!, $corpus: ID!) {
                createNote(
                    documentId: $document, corpusId: $corpus, title: "N", content: "C"
                ) { obj { id myPermissions isPublished } } }""",
            **ids,
        )["createNote"]["obj"]
        everything = {f"{verb}_note" for verb in ("create", "read", "update", "remove")}
        self.assertEqual(set(created["myPermissions"]), everything)
        self.assertFalse(created["isPublished"])
        for user, held in ((self.owner, everything), (self.stranger, {"read_note"})):
            nodes = execute_as(
                user,
                """query ($document: ID!, $corpus: ID!) {
                    document(id: $document) {
                        allNotes(corpusId: $corpus) { id myPermissions } } }""",
                **ids,
            )["document"]["allNotes"]
            rights = {note["id"]: note["myPermissions"] for note in nodes}
            self.assertEqual(set(rights[created["id"]]), held)

    def test_an_explanation_leaves_out_grants_that_do_not_count(self):
        note = self.rows["annotations.note"]
        grant_everything(self.stranger, note)
        explanation = explain_access(self.stranger, note, P.READ)
        self.assertFalse(explanation.allowed)
        self.assertNotIn("grant gives", " ".join(explanation.reasons))

    def test_nothing_is_stored_for_what_an_import_and_a_user_create(self):
        """Labels, annotations, relationships and notes."""
        labels = {
            kind: AnnotationLabel.objects.create(
                text=kind, label_type=kind, creator=self.owner
            )
            for kind in (TOKEN_LABEL, RELATIONSHIP_LABEL, DOC_TYPE_LABEL)
        }
        by_text = {label.text: label for label in labels.values()}
        source, _ = self.documents
        page = {"0": {"bounds": {}, "tokensJsons": [], "rawText": "text"}}
        texts = [
            {
                "id": str(n),
                "annotationLabel": TOKEN_LABEL,
                "rawText": "text",
                "page": 0,
                "annotation_json": page,
                "parent_id": None,
                "annotation_type": TOKEN_LABEL,
                "structural": False,
            }
            for n in range(2)
        ]
        new_ids, _ = import_doc_annotations(
            {"doc_labels": [DOC_TYPE_LABEL], "labelled_text": texts},
            source,
            self.corpus,
            self.owner.pk,
            by_text,
            by_text,
        )
        import_relationships(
            user_id=self.owner.pk,
            doc_obj=source,
            corpus_obj=self.corpus,
            relationships_data=[
                {
                    "id": "r",
                    "relationshipLabel": RELATIONSHIP_LABEL,
                    "source_annotation_ids": ["0"],
                    "target_annotation_ids": ["1"],
                    "structural": False,
                }
            ],
            label_lookup=by_text,
            annotation_id_map=new_ids,
        )
        create_note = """mutation ($document: ID!, $corpus: ID!) {
            createNote(
                documentId: $document, corpusId: $corpus, title: "N", content: "C"
            ) { ok message }
        }"""
        create_label = """mutation ($labels: String!) {
            createAnnotationLabelForLabelset(labelsetId: $labels, text: "New") { ok message }
        }"""
        ids = {
            "document": to_global_id("DocumentType", source.pk),
            "corpus": to_global_id("CorpusType", self.corpus.pk),
        }
        labelset = to_global_id("LabelSetType", self.corpus.label_set_id)
        for data in (
            execute_as(self.owner, create_note, **ids),
            execute_as(self.owner, create_label, labels=labelset),
        ):
            self.assertEqual({row["ok"] for row in data.values()}, {True}, data)
        self.assertEqual(unread_rows(), 0)

    def test_the_command_removes_what_nobody_reads_and_nothing_else(self):
        note = self.rows["annotations.note"]
        relationship = self.rows["annotations.relationship"]
        gone = Relationship.objects.create(
            document=self.documents[0], corpus=self.corpus, creator=self.owner
        )
        team = Group.objects.get(name="Litigation")
        for row in (self.rows["annotations.annotation"], note, relationship, gone):
            grant_everything(self.owner, row)
            grant_everything(team, row)
        gone.delete()  # Its grants stay behind.
        # So do those of a model that was removed.
        removed = ContentType.objects.create(app_label="annotations", model="oldlabel")
        kind = ContentType.objects.get_for_model(Relationship)
        UserObjectPermission.objects.filter(content_type=kind).update(
            content_type=removed
        )
        unread = 4 * 2 * len(VERBS)
        self.assertEqual(unread_rows(), unread)

        # What people use stays.
        set_permissions_for_obj_to_user(self.stranger, self.documents[0], [P.READ])
        used = {
            label: grant_table(apps.get_model(label)).objects.count()
            for label in ("corpuses.corpus", "documents.document")
        }
        access = {label: self.rights(label) for label in self.rows}

        def run(*options) -> str:
            out = StringIO()
            call_command("remove_unread_grants", *options, stdout=out)
            return out.getvalue()

        self.assertIn(f"{unread} unread grants would be deleted", run("--dry-run"))
        self.assertEqual(unread_rows(), unread)
        with patch(f"{COMMAND}.UNREAD_GRANT_BATCH_SIZE", 5):
            self.assertIn(f"{unread} unread grants deleted", run())
        self.assertEqual(unread_rows(), 0)
        self.assertIn("0 unread grants deleted", run())
        for label, count in used.items():
            self.assertEqual(grant_table(apps.get_model(label)).objects.count(), count)
        self.assertEqual({label: self.rights(label) for label in self.rows}, access)
