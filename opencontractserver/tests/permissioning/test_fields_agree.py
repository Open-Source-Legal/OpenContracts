"""A field, count or filter says no more about a row than the row itself would."""

from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.test import override_settings
from walls import barriers

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    AuthorityFrontier,
    AuthorityKeyEquivalence,
    AuthorityNamespace,
    CorpusReference,
)
from opencontractserver.constants.corpus_actions import (
    INTELLIGENCE_SETUP_TEMPLATE_NAMES,
)
from opencontractserver.conversations.models import (
    Conversation,
    ConversationTypeChoices,
    ModerationAction,
)
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionTemplate,
    CorpusActionTrigger,
)
from opencontractserver.corpuses.services import CorpusIntelligenceSetupService
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.extracts.services import MetadataService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_private_names import NamesTestCase
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import Assignment, User
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)


class FieldsAgreeTests(NamesTestCase):
    def test_who_made_an_entry_of_the_registry(self):
        """By the name that others may see, as everywhere else."""
        AuthorityNamespace.objects.create(prefix="ucc", created_by=self.owner)
        AuthorityKeyEquivalence.objects.create(
            from_key="ucc:1", to_key="ucc:2", created_by=self.owner
        )
        root = User.objects.create_superuser("root", password="x")
        for field in ("authorityNamespaces", "authorityKeyEquivalences"):
            with self.subTest(field):
                data = execute_as(
                    root,
                    f"{{ {field} {{ edges {{ node {{ createdByUsername }} }} }} }}",
                )
                names = {
                    edge["node"]["createdByUsername"] for edge in data[field]["edges"]
                }
                self.assertIn("owner", names)
                self.assertNotIn(self.owner.username, names)

    def test_the_corpus_of_a_moderation_action(self):
        """The owner of the document moderates the thread, and may not read the corpus."""
        theirs = Document.objects.create(title="Theirs", creator=self.colleague)
        thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=self.corpus,
            chat_with_document=theirs,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.owner,
        )
        action = ModerationAction.objects.create(
            conversation=thread,
            action_type="lock_thread",
            moderator=self.owner,
            creator=self.owner,
        )

        def named(user):
            data = execute_as(
                user,
                "query ($id: ID!) { moderationAction(id: $id) { corpusId } }",
                id=self.gid(action),
            )
            return data["moderationAction"]["corpusId"]

        self.assertIsNone(named(self.colleague))
        grant(self.colleague, self.corpus, [P.READ])
        self.assertEqual(named(self.colleague), self.gid(self.corpus))
        root = User.objects.create_superuser("root", password="x")
        ModerationAction.objects.filter(pk=action.pk).update(conversation=None)
        self.assertIsNone(named(root))

    def test_with_whom_an_assignment_is_shared(self):
        """It has a rule and no grants, so with nobody."""
        assignment = Assignment.objects.create(
            document=self.document,
            corpus=self.corpus,
            assignor=self.owner,
            assignee=self.colleague,
        )
        for user in (self.owner, self.colleague):
            data = execute_as(
                user,
                "query ($id: ID!) { assignment(id: $id) { objectSharedWith } }",
                id=self.gid(assignment),
            )
            self.assertEqual(data["assignment"]["objectSharedWith"], [])

    def test_which_parts_of_the_bundle_a_corpus_has(self):
        """They are corpus actions, and seen by whoever sees those."""
        template, _ = CorpusActionTemplate.objects.update_or_create(
            name=INTELLIGENCE_SETUP_TEMPLATE_NAMES[0],
            defaults={
                "is_active": True,
                "task_instructions": "Look",
                "trigger": CorpusActionTrigger.ADD_DOCUMENT,
                "creator": self.owner,
            },
        )
        CorpusAction.objects.create(
            name="Describe",
            corpus=self.corpus,
            source_template=template,
            task_instructions="Look",
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            creator=self.owner,
        )
        grant(self.colleague, self.corpus, [P.READ])

        def status(user):
            return CorpusIntelligenceSetupService.status(user, self.corpus.pk).value

        self.assertEqual(status(self.owner).installed_template_names, [template.name])
        shown = status(self.colleague)
        self.assertEqual(shown.installed_template_names, [])
        self.assertEqual(shown.missing_template_names, [])
        self.assertFalse(shown.can_setup)
        grant(self.colleague, self.corpus, [P.CRUD])
        self.assertEqual(
            status(self.colleague).installed_template_names, [template.name]
        )

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_part_behind_a_wall_is_not_installed_again(self):
        """It is not listed, and not missing either: setting up keeps the one there is."""
        name = INTELLIGENCE_SETUP_TEMPLATE_NAMES[0]
        template, _ = CorpusActionTemplate.objects.update_or_create(
            name=name,
            defaults={
                "is_active": True,
                "task_instructions": "Look",
                "trigger": CorpusActionTrigger.ADD_DOCUMENT,
                "creator": self.owner,
            },
        )
        CorpusActionTemplate.objects.exclude(pk=template.pk).update(is_active=False)
        analyzer = Analyzer.objects.create(
            id="reference-enrichment", task_name="enrich", creator=self.owner
        )
        actions = [
            CorpusAction.objects.create(
                name="Part of the bundle",
                corpus=self.corpus,
                trigger=CorpusActionTrigger.ADD_DOCUMENT,
                creator=self.owner,
                **kind,
            )
            for kind in (
                {"source_template": template, "task_instructions": "Look"},
                {"analyzer": analyzer},
            )
        ]

        def status():
            found = CorpusIntelligenceSetupService.status(self.owner, self.corpus.pk)
            assert found.value is not None
            return found.value

        with patch.object(
            CorpusIntelligenceSetupService, "_reference_analyzer", return_value=analyzer
        ), patch.object(
            CorpusIntelligenceSetupService,
            "_reference_action_qs",
            return_value=CorpusAction.objects.filter(analyzer=analyzer),
        ):
            shown = status()
            self.assertTrue(shown.is_fully_set_up)
            self.assertTrue(shown.reference_action_installed)
            self.assertEqual(shown.installed_template_names, [name])
            barriers.screen("Not theirs", [self.owner], actions)
            shown = status()
            self.assertTrue(shown.can_setup)
            self.assertFalse(shown.reference_action_installed)
            self.assertFalse(shown.reference_action_missing)
            self.assertEqual(shown.installed_template_names, [])
            self.assertTrue(shown.is_fully_set_up)
            CorpusAction.objects.filter(analyzer=analyzer).delete()
            self.assertFalse(status().is_fully_set_up)
            self.assertTrue(status().reference_action_missing)

    def test_a_citation_of_something_that_is_not_shown(self):
        """The graph has a node for it, and says no more than the list of citations."""
        source = Annotation.objects.create(
            document=self.document,
            corpus=self.corpus,
            raw_text="UCC 2-207",
            creator=self.owner,
        )
        grant(self.colleague, self.corpus, [P.READ])
        grant(self.colleague, self.document, [P.READ])
        law = Document.objects.create(title="UCC 2-207", creator=self.owner)
        CorpusReference.objects.create(
            corpus=self.corpus,
            source_annotation=source,
            reference_type="LAW",
            canonical_key="ucc:2-207",
            target_document=law,
            creator=self.owner,
        )
        CorpusReference.objects.create(
            corpus=self.corpus,
            source_annotation=source,
            reference_type="LAW",
            canonical_key="ucc:2-209",
            creator=self.owner,
        )
        AuthorityFrontier.objects.create(
            canonical_key="ucc:2-207", discovery_state="ingested"
        )
        AuthorityFrontier.objects.create(
            canonical_key="ucc:2-209", discovery_state="queued"
        )
        data = execute_as(
            self.colleague,
            """query ($corpus: ID!) { governanceGraph(corpusId: $corpus) {
                nodes { id discoveryState } } }""",
            corpus=self.gid(self.corpus),
        )
        states = {
            node["id"]: node["discoveryState"]
            for node in data["governanceGraph"]["nodes"]
            if node["id"].startswith("key:")
        }
        self.assertEqual(states, {"key:ucc:2-207": None, "key:ucc:2-209": "queued"})

    def test_how_two_runs_of_an_extract_differ(self):
        """As far as the viewer sees their schemas and documents."""
        schemas = [
            Fieldset.objects.create(name=name, creator=self.owner)
            for name in ("Old", "New")
        ]
        first = Extract.objects.create(
            name="First", corpus=self.corpus, fieldset=schemas[0], creator=self.owner
        )
        second = Extract.objects.create(
            name="Second",
            corpus=self.corpus,
            fieldset=schemas[1],
            parent_extract=first,
            creator=self.owner,
        )
        second.documents.add(self.document)
        grant(self.colleague, self.corpus, [P.READ])
        for extract in (first, second):
            grant(self.colleague, extract, [P.READ])

        def axis(user):
            data = execute_as(
                user,
                "query ($id: ID!) { extract(id: $id) { iterationAxis } }",
                id=self.gid(second),
            )
            return data["extract"]["iterationAxis"]

        self.assertEqual(axis(self.owner), "FIELDSET")
        self.assertIsNone(axis(self.colleague))
        grant(self.colleague, self.document, [P.READ])
        self.assertEqual(axis(self.colleague), "DOCUMENT_VERSIONS")
        for schema in schemas:
            grant(self.colleague, schema, [P.READ])
        self.assertEqual(axis(self.colleague), "FIELDSET")

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_the_metadata_of_a_document(self):
        """For one document, for several, as a share of the fields, and in a list."""
        schema = Fieldset.objects.create(
            name="House schema", corpus=self.corpus, creator=self.owner
        )
        column = Column.objects.create(
            name="Counterparty",
            fieldset=schema,
            data_type="STRING",
            output_type="str",
            is_manual_entry=True,
            creator=self.owner,
        )
        cell = Datacell.objects.create(
            column=column,
            document=self.document,
            data={"value": "Falcon"},
            data_definition="str",
            creator=self.owner,
        )
        both, neither = (User.objects.create_user(name) for name in ("both", "neither"))
        for user in (self.colleague, both):
            grant(user, self.corpus, [P.READ])
        grant(both, self.document, [P.READ])
        users = (self.owner, self.colleague, both, neither, AnonymousUser())

        def shown():
            """How many of ``users`` see the value, which all four have to agree on."""
            count = 0
            document, corpus = self.document.pk, self.corpus.pk
            for user in users:
                read = MetadataService
                one = read.get_document_metadata(user, document, corpus)
                several = read.get_documents_metadata_batch(user, [document], corpus)
                share = read.get_metadata_completion_status(user, document, corpus)
                listed = Datacell.objects.visible_to_user(user)
                seen = len(one)
                with self.subTest(user=user.get_username()):
                    self.assertEqual(len(several.get(document, [])), seen)
                    self.assertEqual((share or {}).get("filled_fields", 0), seen)
                    self.assertEqual(listed.count(), seen)
                    self.assertEqual(share is not None, document in several)
                count += seen
            return count

        self.assertEqual(shown(), 3)
        for around in (self.corpus, self.document, column, cell):
            with self.subTest(wall=type(around).__name__):
                wall = barriers.screen("Conflict", [self.colleague], [around])
                self.assertEqual(shown(), 2)
                wall.delete()
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        self.assertEqual(shown(), 5)
        # Taken out of the corpus, it takes READ on the document itself.
        DocumentPath.objects.filter(document=self.document).update(is_deleted=True)
        self.assertEqual(shown(), 2)

    def test_filters_that_name_another_row(self):
        analyzer = Analyzer.objects.create(
            id="task.x", task_name="x", creator=self.owner
        )
        analysis = Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=self.corpus, creator=self.owner
        )
        AnnotationLabel.objects.create(
            text="Risk", analyzer=analyzer, is_public=True, creator=self.owner
        )
        Assignment.objects.create(
            assignor=self.colleague,
            assignee=self.colleague,
            document=self.document,
        )
        grant(self.colleague, self.corpus, [P.READ])
        grant(self.colleague, analysis, [P.READ])

        def found(field, argument, row):
            data = execute_as(
                self.colleague,
                f'{{ {field}({argument}: "{self.gid(row)}") {{ edges {{ node '
                "{ id } } } }",
            )
            return len(data[field]["edges"])

        labels = ("annotationLabels", "usedInAnalysisIds", analysis)
        tasks = ("assignments", "documentId", self.document)
        self.assertEqual((found(*labels), found(*tasks)), (0, 0))
        grant(self.colleague, analyzer, [P.READ])
        grant(self.colleague, self.document, [P.READ])
        self.assertEqual((found(*labels), found(*tasks)), (1, 1))
