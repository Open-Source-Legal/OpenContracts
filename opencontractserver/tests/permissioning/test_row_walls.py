"""What ``policies`` does for every model alike: walls around a row, and many rows at once."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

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
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.enrichment.services import CorpusReferenceService
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.shared.request_memo import answering
from opencontractserver.shared.services.authorization import policies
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
from opencontractserver.users.models import User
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

    def views_of(self, row) -> dict[str, tuple[Any, Any]]:
        model, corpus_id, me = type(row), row.corpus_id, self.owner
        ways = {
            "document": lambda: document_rows(model, row.document, corpus_id, me),
            "corpus": lambda: corpus_rows(model, me, corpus_id),
            "search in a corpus": lambda: retrievable(model, me, corpus_id=corpus_id),
            "search": lambda: retrievable(model, me),
        }
        return {f"{model.__name__}, {name}": (row, way) for name, way in ways.items()}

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
            views |= self.views_of(row)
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
    def test_what_is_in_a_hidden_folder_still_counts(self):
        """The counts are those of the corpus, for everyone the same."""
        hidden = self.rows["corpuses.corpusfolder"]
        outer = CorpusFolder.objects.create(
            name="Outer", corpus=hidden.corpus, creator=self.owner
        )
        CorpusFolder.objects.filter(pk=hidden.pk).update(parent=outer)
        filed = DocumentPath.objects.live(corpus_id=hidden.corpus_id)
        filed.filter(pk=filed.first().pk).update(folder=hidden)

        def count():
            folders = FolderCRUDService.get_visible_folders_with_aggregates(
                self.owner, hidden.corpus_id
            )
            return {row.pk: row._descendant_doc_count for row in folders}[outer.pk]

        self.assertEqual(count(), 1)
        barriers.screen("Folder", parties=[self.owner], objects=[hidden])
        self.assertEqual(count(), 1)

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

    def results_of_runs(self, count) -> list[list[Any]]:
        """Rows of three models, each made by a run, or part of a schema, of its own."""
        made: list[list[Any]] = [[], [], []]
        for number in range(count):
            schema = Fieldset.objects.create(name=f"S{number}", creator=self.owner)
            extract = Extract.objects.create(
                name="E", corpus=self.corpus, fieldset=schema, creator=self.owner
            )
            column = Column.objects.create(
                name="C", fieldset=schema, output_type="str", creator=self.owner
            )
            mine = {"document": self.documents[0], "creator": self.owner}
            cell = Datacell.objects.create(
                extract=extract, column=column, data_definition="str", **mine
            )
            analysis = Analysis.objects.create(
                analyzer=self.rows["analyzer.analyzer"],
                analyzed_corpus=self.corpus,
                creator=self.former,
            )
            grant(self.owner, analysis, [P.CRUD])
            quoted, found = (
                Annotation.objects.create(corpus=self.corpus, **source, **mine)
                for source in (
                    {"created_by_extract": extract},
                    {"created_by_analysis": analysis},
                )
            )
            for rows, new in zip(made, ((cell,), (column,), (quoted, found))):
                rows.extend(stored(row) for row in new)
        return made

    def test_rows_with_parents_of_their_own_take_no_more_queries(self):
        costs = []
        for count in (2, 7):
            for rows in self.results_of_runs(count):
                model = type(rows[0]).__name__
                held = []
                cost = self.queries(lambda: held.append(rights(rows, self.owner)))
                costs.append((model, cost))
                for row in rows:
                    with self.subTest(model=model):
                        self.assertIn(P.UPDATE, held[0][row.pk])
        self.assertEqual(costs[:3], costs[3:])

    def test_nor_does_what_made_the_rows_of_a_page(self):
        """Another thread grants something once the runs of a page have been looked up."""
        load = policies.load_for_checks

        def meanwhile(*args):
            load(*args)
            with answering(SimpleNamespace()):
                grant(self.former, self.corpus, [P.READ])

        costs = []
        for count in (2, 7):
            cells = self.results_of_runs(count)[0]
            with patch.object(policies, "load_for_checks", meanwhile):
                with CaptureQueriesContext(connection) as captured:
                    held = rights(cells, self.owner)
            self.assertTrue(all(P.UPDATE in held[cell.pk] for cell in cells))
            costs.append(
                sum('FROM "extracts_extract"' in each["sql"] for each in captured)
            )
        self.assertEqual(costs[0], costs[1])

    def test_a_grant_to_somebody_else_costs_a_page_one_query(self):
        """Another thread grants something as soon as the page has loaded its grants."""
        pages = [self.corpus]
        for number in range(6):
            pages.append(Corpus.objects.create(title=f"C{number}", creator=self.owner))
        for corpus in pages:
            grant(self.colleague, corpus, [P.CRUD])
        load = policies.load_for_checks

        def meanwhile(*args):
            load(*args)
            with answering(SimpleNamespace()):
                grant(self.former, self.corpus, [P.READ])

        def page():
            with answering(SimpleNamespace()):
                found = rights([stored(row) for row in pages], self.colleague)
            self.assertTrue(all(P.UPDATE in each for each in found.values()))

        with patch.object(policies, "load_for_checks", meanwhile):
            with CaptureQueriesContext(connection) as captured:
                page()
        table = "corpuses_corpususerobjectpermission"
        asked = [
            query["sql"]
            for query in captured
            if query["sql"].startswith("(SELECT") and table in query["sql"]
        ]
        self.assertEqual(len(asked), 2)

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

    @enforced
    def test_cells_have_one_answer_too(self):
        """Of an extract, of the metadata of a corpus, and of a schema without either."""
        document, other = self.documents
        reviewer = User.objects.create_user("reviewer")
        grant(reviewer, self.corpus, [P.CRUD])
        grant(reviewer, document, [P.READ])
        extract = self.rows["extracts.extract"]
        grant(self.colleague, extract, [P.READ, P.UPDATE])
        metadata, _ = Fieldset.objects.get_or_create(
            corpus=self.corpus, defaults={"name": "Fields", "creator": self.owner}
        )
        loose = Fieldset.objects.create(
            name="Loose", is_public=True, creator=self.owner
        )
        cells = []
        for schema, run in ((loose, extract), (metadata, None), (loose, None)):
            for name, writer in (("A", self.owner), ("B", self.colleague)):
                column = Column.objects.create(
                    name=name, fieldset=schema, output_type="str", creator=self.owner
                )
                for each in (document, other):
                    cell = Datacell.objects.create(
                        extract=run,
                        column=column,
                        document=each,
                        data_definition="str",
                        creator=writer,
                    )
                    cells.append(cell)
        people = (self.owner, self.colleague, reviewer, self.superuser)
        actions = (P.UPDATE, P.DELETE, P.CRUD)

        def answers() -> dict[tuple[Any, ...], bool]:
            found = {}
            for user in people:
                held = rights([stored(cell) for cell in cells], user)
                for action in actions:
                    pks = {cell.pk for cell in cells}
                    rows = allowed(Datacell.objects.filter(pk__in=pks), user, action)
                    listed = set(rows.values_list("pk", flat=True))
                    for number, cell in enumerate(cells):
                        with self.subTest(user=user, action=action, cell=number):
                            said = can(user, stored(cell), action)
                            self.assertEqual(cell.pk in listed, said)
                            if action != P.CRUD:
                                self.assertEqual(action in held[cell.pk], said)
                        found[user.username, number, action] = said
            return found

        before = answers()
        # A metadata value goes by the corpus, whoever wrote it, and takes the document.
        value, value_elsewhere = 6, 5
        self.assertTrue(before["reviewer", value, P.UPDATE])
        self.assertFalse(before["reviewer", value_elsewhere, P.UPDATE])
        self.assertFalse(before[self.colleague.username, value, P.UPDATE])
        self.assertIn(True, {said for key, said in before.items() if key[1] >= 8})
        barriers.hold("Kept", [document], ["documents.update_document"])
        after = answers()
        self.assertFalse(after["reviewer", value, P.UPDATE])
        self.assertTrue(after["reviewer", value, P.DELETE])
        # The value stays when the document goes to the trash, and nobody changes it there.
        self.corpus.remove_document(document=document, user=self.owner)
        trashed = answers()
        for user in people:
            self.assertFalse(trashed[user.username, value, P.DELETE])
        self.assertTrue(can(self.owner, stored(cells[value]), P.READ))

    def test_values_of_many_documents_take_no_more_queries(self):
        """Each is of a document of its own."""
        metadata, _ = Fieldset.objects.get_or_create(
            corpus=self.corpus, defaults={"name": "Fields", "creator": self.owner}
        )
        column = Column.objects.create(
            name="Term", fieldset=metadata, output_type="str", creator=self.owner
        )
        costs = []
        for count in (2, 6):
            pks = []
            for number in range(count):
                document, *_ = self.corpus.add_document(
                    document=Document.objects.create(
                        title=f"{count}-{number}", creator=self.owner
                    ),
                    user=self.owner,
                )
                pks.append(
                    Datacell.objects.create(
                        column=column,
                        document=document,
                        data_definition="str",
                        creator=self.owner,
                    ).pk
                )
            cells = list(Datacell.objects.filter(pk__in=pks))
            held: list[Any] = []
            costs.append(self.queries(lambda: held.append(rights(cells, self.owner))))
            self.assertTrue(all(P.UPDATE in held[0][pk] for pk in pks))
        self.assertEqual(costs[0], costs[1])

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
