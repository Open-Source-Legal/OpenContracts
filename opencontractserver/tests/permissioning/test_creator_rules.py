"""Rights that rest on having created something.

``creator=user`` alone forgets two things: an ethical wall stops the creator like
anyone else, and most edits can be delegated with an UPDATE grant.
"""

from base64 import b64encode
from contextlib import contextmanager
from typing import ClassVar

from django.contrib.auth.models import AnonymousUser
from django.db.models.signals import pre_save
from django.test import TestCase
from walls import barriers

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    Annotation,
    Relationship,
    StructuralAnnotationSet,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, IngestionSource
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.shared.services.authorization.explain import explain_access
from opencontractserver.shared.services.authorization.roles import owned_rows
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_ethical_walls import (
    EthicalWallCase,
    User,
    enforced,
)
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.services.automation_credentials import (
    _management_corpuses,
)
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.image_generation import generate_monogram_logo
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user
from opencontractserver.worker_uploads.models import WorkerAccount
from opencontractserver.worker_uploads.services import (
    CorpusAccessTokenService,
    WorkerDocumentUploadService,
)

MODERATORS = """
    mutation ($corpus: String!, $user: String!) {
        addModerator(corpusId: $corpus, userId: $user, permissions: ["lock_threads"]) {
            ok message
        }
        updateModeratorPermissions(
            corpusId: $corpus, userId: $user, permissions: ["pin_threads"]
        ) { ok message }
        removeModerator(corpusId: $corpus, userId: $user) { ok message }
    }
"""


DESCRIBE = """
    mutation ($corpus: String!, $icon: String!, $article: ID!) {
        updateCorpus(id: $corpus, description: "Short", icon: $icon) { ok message }
        updateCorpusDescription(corpusId: $article, newContent: "# Long") { ok }
    }
"""


class CorpusDescriptionTests(TestCase):
    """The article of a corpus is written by its creator. The rest takes UPDATE."""

    def describe(self, user) -> tuple[bool, bool]:
        corpus = to_global_id("CorpusType", self.corpus.pk)
        logo, _extension = generate_monogram_logo("Leases")
        icon = "data:image/png;base64," + b64encode(logo).decode()
        data = execute_as(user, DESCRIBE, corpus=corpus, icon=icon, article=corpus)
        self.corpus.refresh_from_db()
        return data["updateCorpus"]["ok"], data["updateCorpusDescription"]["ok"]

    def setUp(self):
        self.owner, self.editor, self.reader = (
            User.objects.create_user(username=name)
            for name in ("owner", "editor", "reader")
        )
        self.corpus = Corpus.objects.create(title="Leases", creator=self.owner)
        set_permissions_for_obj_to_user(self.editor, self.corpus, [P.READ, P.UPDATE])
        set_permissions_for_obj_to_user(self.reader, self.corpus, [P.READ])

    def test_update_is_enough_for_the_short_text_and_the_icon(self):
        self.assertEqual(self.describe(self.reader), (False, False))
        self.assertFalse(self.corpus.icon)

        self.assertEqual(self.describe(self.editor), (True, False))
        self.assertEqual(self.corpus.description, "Short")
        self.assertTrue(self.corpus.icon)

        self.assertEqual(self.describe(self.owner), (True, True))


DELETE_RUN = {
    Extract: "mutation ($id: String!) { deleteExtract(id: $id) { ok } }",
    Analysis: "mutation ($id: String!) { deleteAnalysis(id: $id) { ok } }",
}


class LostCorpusTests(TestCase):
    """Nobody changes what they cannot read.

    ``user_can`` did not say so. The mutations asked for READ on their own.
    """

    def setUp(self):
        owner = User.objects.create_user("lost-owner")
        self.user = User.objects.create_user("lost-colleague")
        self.corpus = Corpus.objects.create(title="Matter", creator=owner)
        common = {"creator": self.user}
        self.rows = [
            Extract.objects.create(
                name="Run",
                corpus=self.corpus,
                fieldset=Fieldset.objects.create(name="Fields", **common),
                **common,
            ),
            Analysis.objects.create(
                analyzer=Analyzer.objects.create(
                    id="task.lost", task_name="tasks.lost", **common
                ),
                analyzed_corpus=self.corpus,
                **common,
            ),
        ]

    def test_people_delete_their_own_runs_while_they_can_read_the_corpus(self):
        for actions, deleted in (([], False), ([P.READ], True)):
            set_permissions_for_obj_to_user(self.user, self.corpus, actions)
            for row in self.rows:
                model = type(row)
                with self.subTest(model=model.__name__, actions=actions):
                    self.assertEqual(row.user_can(self.user, P.DELETE), deleted)
                    gid = to_global_id(f"{model.__name__}Type", row.pk)
                    try:
                        data = execute_as(self.user, DELETE_RUN[model], id=gid)
                        (result,) = data.values()
                        answer = result["ok"]
                    except AssertionError as error:  # ``deleteExtract`` raises.
                        self.assertIn("does not exist", str(error))
                        answer = False
                    self.assertEqual(answer, deleted)
                    self.assertNotEqual(
                        model.objects.filter(pk=row.pk).exists(), deleted
                    )

    def test_a_grant_to_change_a_corpus_needs_the_one_to_read_it(self):
        rename = """mutation ($id: String!) {
            updateCorpus(id: $id, title: "Renamed") { ok }
        }"""
        for actions, renamed in (([P.UPDATE], False), ([P.READ, P.UPDATE], True)):
            with self.subTest(actions=actions):
                set_permissions_for_obj_to_user(self.user, self.corpus, actions)
                execute_as(
                    self.user, rename, id=to_global_id("CorpusType", self.corpus.pk)
                )
                self.corpus.refresh_from_db()
                self.assertEqual(self.corpus.title == "Renamed", renamed)
        set_permissions_for_obj_to_user(self.user, self.corpus, [P.UPDATE])
        explanation = explain_access(self.user, self.corpus, P.UPDATE)
        self.assertFalse(explanation.allowed)
        self.assertIn("READ is refused", explanation.reasons[-1])

    def test_a_grant_to_change_a_schema_does_not_open_its_columns(self):
        schema = Fieldset.objects.create(name="Schema", creator=self.corpus.creator)
        column = Column.objects.create(
            name="Party", fieldset=schema, output_type="str", creator=schema.creator
        )
        for actions, allowed in (([P.UPDATE], False), ([P.READ, P.UPDATE], True)):
            set_permissions_for_obj_to_user(self.user, schema, actions)
            self.assertEqual(column.user_can(self.user, P.UPDATE), allowed)


@enforced
class WalledCreatorTests(EthicalWallCase):
    """The creator of a matter is screened from it, for instance after a conflict."""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="wall-admin")

    def screen(self, *parties):
        barriers.screen(
            "Conflict", parties=parties, objects=[self.matter], reference="CONF-1"
        )

    def test_owned_rows(self):
        both = {self.matter, self.other_matter}

        def owned(user, **kwargs):
            # Everyone also has a personal corpus.
            return both & set(owned_rows(Corpus.objects.all(), user, **kwargs))

        self.assertEqual(owned(self.owner), both)
        self.assertEqual(owned(self.colleague), set())
        self.assertEqual(owned(self.admin), set())
        self.assertEqual(owned(self.admin, admins=True), both)
        self.assertEqual(owned(AnonymousUser(), admins=True), set())

        self.screen(self.owner, self.admin)
        self.assertEqual(owned(self.owner), {self.other_matter})
        self.assertEqual(owned(self.admin, admins=True), {self.other_matter})

    def test_superusers_repair_structure_they_can_read_unless_a_wall_or_hold_stops_it(
        self,
    ):
        shared = StructuralAnnotationSet.objects.create(content_hash="wall-structure")
        Document.objects.filter(pk=self.document.pk).update(
            structural_annotation_set=shared
        )
        common = {"structural": True, "creator": self.owner}
        rows = [
            model.objects.create(**place, **common)
            for model in (Annotation, Relationship)
            for place in ({"document": self.document}, {"structural_set": shared})
        ]

        def repaired(action=P.UPDATE):
            return {row.user_can(self.admin, action) for row in rows}

        self.assertEqual(repaired(), {False})
        set_permissions_for_obj_to_user(self.admin, self.document, [P.READ])
        self.assertEqual(repaired(), {True})
        self.assertFalse(any(row.user_can(self.owner, P.UPDATE) for row in rows))
        with self.subTest("a wall"):
            wall = barriers.screen("S", parties=[self.admin], objects=[self.document])
            self.assertEqual(repaired(), {False})
            wall.delete()
            self.assertEqual(repaired(), {True})
        # The parser output of a document is shared by all its copies.
        copy = Document.objects.create(
            title="Copy", creator=self.owner, structural_annotation_set=shared
        )
        with self.subTest("a legal hold"):
            for held, expected in ((self.document, {False}), (copy, {True, False})):
                hold = barriers.hold(
                    f"Hold {held.pk}",
                    objects=[held],
                    permissions=["documents.remove_document"],
                )
                self.assertEqual(repaired(P.DELETE), expected)
                self.assertEqual(repaired(), {True})
                self.assertEqual(repaired(P.READ), {True})
                hold.delete()

    def test_a_screened_creator_does_not_choose_moderators(self):
        def appoint():
            data = execute_as(
                self.owner,
                MODERATORS,
                corpus=to_global_id("CorpusType", self.matter.pk),
                user=to_global_id("UserType", self.colleague.pk),
            )
            return {(row["ok"], row["message"]) for row in data.values()}

        self.assertEqual({ok for ok, _ in appoint()}, {True})
        self.screen(self.owner)
        self.assertEqual(appoint(), {(False, "Corpus not found")})

    def test_worker_tokens_and_uploads(self):
        worker = WorkerAccount.create_with_user(name="scanner", creator=self.admin)

        def reach(user):
            created = CorpusAccessTokenService.create_token(
                user, worker_account_id=worker.pk, corpus_id=self.matter.pk
            )
            return (
                created.ok,
                CorpusAccessTokenService.list_for_corpus(user, self.matter.pk).ok,
                WorkerDocumentUploadService.list_for_corpus(user, self.matter.pk).ok,
                self.matter in _management_corpuses(user),
            )

        for user in (self.owner, self.admin):
            self.assertEqual(reach(user), (True,) * 4, user)
        self.assertEqual(reach(self.colleague), (False,) * 4)
        token = self.matter.worker_access_tokens.first()

        self.screen(self.owner, self.admin)
        for user in (self.owner, self.admin):
            self.assertEqual(reach(user), (False,) * 4, user)
            self.assertFalse(CorpusAccessTokenService.revoke_token(user, token.pk).ok)

    def test_ingestion_sources_stay_with_their_creator(self):
        source = IngestionSource.objects.create(name="Feed", creator=self.owner)
        set_permissions_for_obj_to_user(self.colleague, source, [P.CRUD])
        rename = """
            mutation ($id: ID!, $name: String) {
                updateIngestionSource(id: $id, name: $name) { ok }
                deleteIngestionSource(id: $id) { ok }
            }
        """
        gid = to_global_id("IngestionSourceType", source.pk)
        for user, expected in ((self.colleague, False), (self.owner, True)):
            data = execute_as(user, rename, id=gid, name="Renamed")
            self.assertEqual({row["ok"] for row in data.values()}, {expected})
        self.assertFalse(IngestionSource.objects.exists())


CELL = """
    mutation ($cell: String!, $value: GenericScalar!) {
        approveDatacell(datacellId: $cell) { ok }
        rejectDatacell(datacellId: $cell) { ok }
        editDatacell(datacellId: $cell, editedData: $value) { ok }
    }
"""
COLUMN = """
    mutation ($id: ID!, $name: String) { updateColumn(id: $id, name: $name) { ok } }
"""


@enforced
class ExtractEditTests(EthicalWallCase):
    """UPDATE on an extract covers its cells, and on a fieldset its columns."""

    extract: ClassVar[Extract]
    fieldset: ClassVar[Fieldset]
    column: ClassVar[Column]
    cell: ClassVar[Datacell]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.fieldset = Fieldset.objects.create(name="Terms", creator=cls.owner)
        cls.column = Column.objects.create(
            name="Cap", fieldset=cls.fieldset, output_type="str", creator=cls.owner
        )
        cls.extract = Extract.objects.create(
            name="Caps", corpus=cls.matter, fieldset=cls.fieldset, creator=cls.owner
        )
        cls.cell = Datacell.objects.create(
            extract=cls.extract,
            column=cls.column,
            document=cls.document,
            data={"data": "1M"},
            data_definition="str",
            creator=cls.owner,
        )

    def edit(self, user) -> set[bool]:
        data = execute_as(
            user,
            CELL,
            cell=to_global_id("DatacellType", self.cell.pk),
            value={"data": f"edited by {user.username}"},
        )
        return {row["ok"] for row in data.values()}

    def rename(self, user) -> bool:
        gid = to_global_id("ColumnType", self.column.pk)
        return execute_as(user, COLUMN, id=gid, name=user.username)["updateColumn"][
            "ok"
        ]

    def share(self, *actions):
        for row in (self.extract, self.fieldset):
            set_permissions_for_obj_to_user(self.colleague, row, list(actions))

    def test_an_update_grant_is_enough_and_read_is_not(self):
        self.assertEqual(self.edit(self.owner), {True})
        self.share(P.READ)
        self.assertEqual(self.edit(self.colleague), {False})
        self.assertFalse(self.rename(self.colleague))

        self.share(P.READ, P.UPDATE)
        self.assertEqual(self.edit(self.colleague), {True})
        self.assertTrue(self.rename(self.colleague))
        self.cell.refresh_from_db()
        self.assertEqual(self.cell.rejected_by, self.colleague)
        self.assertEqual(
            self.cell.corrected_data, {"data": f"edited by {self.colleague.username}"}
        )

    def test_a_document_the_editor_cannot_read_keeps_its_cells(self):
        self.share(P.READ, P.UPDATE)
        set_permissions_for_obj_to_user(self.colleague, self.document, [])
        self.assertEqual(self.edit(self.colleague), {False})

    def test_a_wall_stops_the_creator_too(self):
        self.share(P.READ, P.UPDATE)
        barriers.screen(
            "Conflict",
            parties=[self.owner, self.colleague],
            objects=[self.matter],
            reference="CONF-2",
        )
        for user in (self.owner, self.colleague):
            self.assertEqual(self.edit(user), {False})
        self.cell.refresh_from_db()
        self.assertIsNone(self.cell.corrected_data)

    def test_a_review_keeps_a_correction_that_arrives_meanwhile(self):
        """Several people may work on one cell, so each edit writes its own part."""
        correction = {"data": "2M"}

        def correct(sender, instance, **kwargs):
            Datacell.objects.filter(pk=instance.pk).update(corrected_data=correction)

        cell = to_global_id("DatacellType", self.cell.pk)
        for action in ("approve", "reject"):
            Datacell.objects.filter(pk=self.cell.pk).update(corrected_data=None)
            with self.subTest(action=action), self.correcting(correct):
                execute_as(
                    self.owner,
                    f"mutation ($id: String!) {{ {action}Datacell(datacellId: $id) "
                    "{ ok } }",
                    id=cell,
                )
                self.cell.refresh_from_db()
                self.assertEqual(self.cell.corrected_data, correction)

    @contextmanager
    def correcting(self, receiver):
        pre_save.connect(receiver, sender=Datacell)
        try:
            yield
        finally:
            pre_save.disconnect(receiver, sender=Datacell)

    def test_a_cell_someone_else_extracted_is_covered_by_the_extract(self):
        Datacell.objects.filter(pk=self.cell.pk).update(creator=self.stranger)
        self.assertEqual(self.edit(self.owner), {True})
