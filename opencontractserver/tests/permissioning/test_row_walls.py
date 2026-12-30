"""What ``policies`` does for every model alike: walls around a row, and many rows at once."""

from types import SimpleNamespace
from typing import Any

from django.contrib.auth.models import AnonymousUser, Permission
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from walls import barriers

from opencontractserver.analyzer.models import Analysis
from opencontractserver.annotations.models import Annotation, Note, Relationship
from opencontractserver.annotations.services import AnnotationService
from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.corpuses.services import FolderCRUDService
from opencontractserver.documents.models import Document
from opencontractserver.enrichment.services import CorpusReferenceService
from opencontractserver.shared.request_memo import answering
from opencontractserver.shared.services.authorization.actions import VERBS
from opencontractserver.shared.services.authorization.annotation_rights import (
    parent_rights,
    project_rights,
    row_rights,
)
from opencontractserver.shared.services.authorization.annotations import (
    attached_corpus_annotations,
    corpus_rows,
    document_rows,
)
from opencontractserver.shared.services.authorization.policies import (
    POLICIES,
    STANDARD,
    allowed,
    can,
    rights,
    visible,
)
from opencontractserver.shared.services.authorization.retrieval import retrievable
from opencontractserver.tests.permissioning.test_policies import PolicyCase
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

enforced = override_settings(WALLS_ENFORCE_WALLS=True)


def permission(row, action) -> str | None:
    """The permission on ``row`` that a wall can name. Some models have none."""
    codename = f"{VERBS[action]}_{row._meta.model_name}"
    names = Permission.objects.filter(
        codename=codename, content_type__app_label=row._meta.app_label
    )
    return f"{row._meta.app_label}.{codename}" if names.exists() else None


def stored(row):
    return type(row)._base_manager.get(pk=row.pk)


class RowWallTests(PolicyCase):
    def answers(self, user, row, action) -> set[bool]:
        """What each way to ask says. They have to agree."""
        rows = type(row)._default_manager.filter(pk=row.pk)
        return {
            can(user, stored(row), action),
            allowed(rows, user, action).exists(),
            action in rights([stored(row)], user)[row.pk],
        }

    @enforced
    def test_a_hold_around_a_row_stops_its_change(self):
        """Whatever the rule of the model rests on, and whoever asks."""
        held = 0
        for label, row in self.rows.items():
            for user in (self.owner, self.superuser):
                for action in (P.UPDATE, P.DELETE):
                    name = permission(row, action)
                    if name is None or not can(user, stored(row), action):
                        continue
                    with self.subTest(model=label, user=user, action=action):
                        wall = barriers.hold(f"{label} {action}", [row], [name])
                        self.assertEqual(self.answers(user, row, action), {False})
                        self.assertEqual(self.answers(user, row, P.READ), {True})
                        wall.delete()
                        self.assertEqual(self.answers(user, row, action), {True})
                        held += 1
        self.assertGreater(held, 60)

    @enforced
    def test_a_screen_around_a_row_hides_it(self):
        for label, row in self.rows.items():
            with self.subTest(model=label):
                self.assertEqual(
                    self.answers(self.owner, row, P.READ),
                    {can(self.owner, stored(row), P.READ)},
                )
                wall = barriers.screen(label, parties=[self.owner], objects=[row])
                self.assertEqual(self.answers(self.owner, row, P.READ), {False})
                self.assertEqual(self.answers(self.owner, row, P.UPDATE), {False})
                wall.delete()

    def views(self) -> dict[str, tuple[Any, Any]]:
        """Where a row shows with its corpus or its document: the row, and what is there."""
        note, link, clause, tie, folder = (
            self.rows[label]
            for label in (
                "annotations.note",
                "annotations.corpusreference",
                "annotations.annotation",
                "annotations.relationship",
                "corpuses.corpusfolder",
            )
        )
        me = self.owner
        views: dict[str, tuple[Any, Any]] = {
            "folders": (
                folder,
                lambda: FolderCRUDService.get_visible_folders(me, folder.corpus_id),
            ),
            "one folder": (
                folder,
                lambda: filter(
                    None, [FolderCRUDService.get_folder_by_id(me, folder.pk)]
                ),
            ),
            "references": (
                link,
                lambda: CorpusReferenceService.for_corpus(me, link.corpus_id),
            ),
            "notes": (note, lambda: Note.objects.visible_to_user(me)),
            "badges of a corpus": (
                clause,
                lambda: attached_corpus_annotations(me, clause.corpus_id),
            ),
        }
        for row in (clause, tie):
            model, name = type(row), type(row).__name__
            views |= {
                f"{name}, document": (
                    row,
                    lambda m=model, r=row: document_rows(
                        m, r.document, r.corpus_id, me
                    ),
                ),
                f"{name}, corpus": (
                    row,
                    lambda m=model, r=row: corpus_rows(m, me, r.corpus_id),
                ),
                f"{name}, search in a corpus": (
                    row,
                    lambda m=model, r=row: retrievable(m, me, corpus_id=r.corpus_id),
                ),
                f"{name}, search": (row, lambda m=model: retrievable(m, me)),
            }
        return views

    @enforced
    def test_it_hides_there_too(self):
        for name, (row, shown) in self.views().items():
            with self.subTest(name):
                self.assertIn(row.pk, {each.pk for each in shown()})
                wall = barriers.screen(name, parties=[self.owner], objects=[row])
                self.assertNotIn(row.pk, {each.pk for each in shown()})
                wall.delete()

    @enforced
    def test_a_folder_in_one_that_is_hidden_shows_at_the_top(self):
        """Without the name of the other."""
        hidden = self.rows["corpuses.corpusfolder"]
        inner = CorpusFolder.objects.create(
            name="Inner", corpus=hidden.corpus, parent=hidden, creator=self.owner
        )
        barriers.screen("Folder", parties=[self.owner], objects=[hidden])
        listed = {
            folder.pk: folder
            for folder in FolderCRUDService.get_visible_folders_with_aggregates(
                self.owner, hidden.corpus_id
            )
        }
        self.assertNotIn(hidden.pk, listed)
        self.assertIsNone(listed[inner.pk].parent)
        self.assertEqual(listed[inner.pk]._path, "Inner")

    @enforced
    def test_the_flags_of_an_annotation_follow(self):
        """``myPermissions`` is worked out in two ways. Both know about the row."""
        for label in ("annotations.annotation", "annotations.relationship"):
            row = self.rows[label]
            with self.subTest(model=label):
                self.assertTrue(row_rights(stored(row), self.owner).update)
                wall = barriers.hold(label, [row], [permission(row, P.UPDATE)])
                parents = parent_rights(self.owner, row.document_id, row.corpus_id)
                self.assertTrue(parents.update)
                rows = document_rows(
                    type(row), row.document, row.corpus_id, self.owner
                ).annotate(**project_rights(self.owner, *parents, model=type(row)))
                self.assertFalse(rows.get(pk=row.pk)._can_update)
                self.assertTrue(rows.get(pk=row.pk)._can_delete)
                flags = row_rights(stored(row), self.owner)
                self.assertEqual((flags.update, flags.delete), (False, True))
                wall.delete()

    @enforced
    def test_a_visitor_reads_a_document_view_like_its_list(self):
        """A wall can name READ of the corpus alone, and leave its public documents."""
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        Document.objects.filter(pk=self.documents[0].pk).update(is_public=True)
        row, visitor = self.rows["annotations.annotation"], AnonymousUser()

        def shown():
            view = AnnotationService.get_document_annotations(
                document_id=row.document_id, user=visitor, corpus_id=row.corpus_id
            )
            listed = corpus_rows(Annotation, visitor, row.corpus_id)
            return tuple(rows.filter(pk=row.pk).exists() for rows in (view, listed))

        self.assertEqual(shown(), (True, True))
        barriers.restrict("Ours", [self.owner], [self.corpus], ["corpuses.read_corpus"])
        self.assertEqual(shown(), (False, False))


class ManyRowsTests(PolicyCase):
    def queries(self, ask) -> int:
        with CaptureQueriesContext(connection) as captured:
            ask()
        return len(captured)

    def test_a_model_that_nobody_changes_takes_one_query(self):
        """What its rows belong to makes no difference to the answer."""
        fixed = {
            "annotations.corpusreference",
            "annotations.noterevision",
            "badges.userbadge",
            "conversations.userreputation",
            "documents.documentpath",
            "documents.documentsummaryrevision",
        }
        for label in fixed:
            row = stored(self.rows[label])
            with self.subTest(model=label):
                self.assertEqual(self.queries(lambda: rights([row], self.owner)), 1)
                self.assertEqual(rights([row], self.owner)[row.pk], {P.READ})

    def test_a_label_set_answers_read_in_one_query(self):
        row = stored(self.rows["annotations.labelset"])
        self.assertEqual(self.queries(lambda: can(self.colleague, row, P.READ)), 1)
        self.assertTrue(can(self.colleague, row, P.READ))

    def test_only_the_standard_rule_and_notes_answer_read_by_themselves(self):
        """All others ask the list, so READ is written once."""
        own = {label for label, policy in POLICIES.items() if policy.read is not None}
        standard = {label for label, policy in POLICIES.items() if policy is STANDARD}
        self.assertEqual(own - standard, {"annotations.note"})

    def variants(self) -> list[Any]:
        """Rows whose rights differ, by what they were made by and where they are."""
        document, other = self.documents
        analyzer = self.rows["analyzer.analyzer"]
        private = Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=self.corpus, creator=self.former
        )
        shared = Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=self.corpus, creator=self.former
        )
        grant(self.colleague, shared, [P.CRUD, P.COMMENT])
        made = []
        for model, text in ((Annotation, {"raw_text": "x"}), (Relationship, {})):
            for extra in (
                {},
                {"created_by_analysis": private},
                {"created_by_analysis": shared},
                {"creator": self.colleague, "created_by_analysis": private},
                {"structural": True},
                {"document": other},
                {"corpus": None},
            ):
                values = {
                    "document": document,
                    "corpus": self.corpus,
                    "creator": self.owner,
                    **text,
                    **extra,
                }
                made.append(model.objects.create(**values))
        return made

    def test_the_query_for_changes_agrees_with_the_check(self):
        made = self.variants()
        document, other = self.documents
        actions = (P.CREATE, P.UPDATE, P.DELETE, P.COMMENT, P.CRUD, P.PUBLISH, P.ALL)
        for open_to_comments in (False, True):
            Corpus.objects.filter(pk=self.corpus.pk).update(
                allow_comments=open_to_comments
            )
            for held in ([P.READ], [P.READ, P.UPDATE, P.COMMENT], [P.CRUD, P.COMMENT]):
                grant(self.colleague, self.corpus, held)
                grant(self.colleague, document, held)
                grant(self.colleague, other, [P.READ])
                for user in (self.owner, self.colleague, self.superuser, self.stranger):
                    for action in actions:
                        for model in (Annotation, Relationship):
                            rows = [row for row in made if type(row) is model]
                            pks = [row.pk for row in rows]
                            found = allowed(
                                model.objects.filter(pk__in=pks), user, action
                            )
                            with self.subTest(
                                user=user,
                                action=action,
                                held=held,
                                comments=open_to_comments,
                                model=model,
                            ):
                                self.assertEqual(
                                    set(found.values_list("pk", flat=True)),
                                    {
                                        row.pk
                                        for row in rows
                                        if can(user, stored(row), action)
                                    },
                                )

    def test_it_loads_no_rows(self):
        self.variants()
        rows = allowed(Annotation.objects.all(), self.owner, P.UPDATE)
        self.assertEqual(self.queries(lambda: rows.count()), 1)
        with answering(SimpleNamespace()):
            built = self.queries(
                lambda: allowed(Annotation.objects.all(), self.owner, P.UPDATE)
            )
        self.assertEqual(built, 0)
        self.assertTrue(rows.exists())
        self.assertLessEqual(
            set(rows.values_list("pk", flat=True)),
            set(
                visible(Annotation.objects.all(), self.owner).values_list(
                    "pk", flat=True
                )
            ),
        )
