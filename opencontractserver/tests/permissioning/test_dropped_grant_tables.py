"""The migrations that drop the grant tables no rule reads, and the way back."""

from django.contrib.auth.models import Permission
from django.db import connection, transaction

from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.annotations.models import Annotation
from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.documents.models import Document
from opencontractserver.tests.permissioning.test_guardian_upgrade import (
    GuardianUpgradeTestCase,
)
from opencontractserver.users.models import User
from opencontractserver.utils.extraction_grounding import without_references

NAME = "drop_unread_grant_tables"


class DroppedGrantTableTests(GuardianUpgradeTestCase):
    def setUp(self):
        self.owner = User.objects.create_user("drop-owner")
        self.reader = User.objects.create_user("drop-reader")
        document = Document.objects.create(title="Lease", creator=self.owner)
        corpus = Corpus.objects.create(title="Leases", creator=self.owner)
        self.rows = {
            "annotations": Annotation.objects.create(
                document=document, corpus=corpus, creator=self.owner
            ),
            "corpuses": CorpusFolder.objects.create(
                name="2026", corpus=corpus, creator=self.owner
            ),
            "agents": AgentConfiguration.objects.create(
                name="Helper", system_instructions="Help", creator=self.owner
            ),
        }
        self.drops = {
            app: (app, name)
            for app, name in self.loader.graph.nodes
            if name.endswith(NAME)
        }

    def grant_tables(self) -> set[str]:
        """Those in the database, whether or not a model stands for them."""
        names = connection.introspection.table_names()
        return {name for name in names if name.endswith("objectpermission")}

    def before(self, app):
        """The models as they were before ``app`` dropped its tables."""
        return self.loader.project_state(self.drops[app], at_end=False).apps

    def test_tables_go_with_their_grants_and_come_back_empty(self):
        kept = self.grant_tables()
        self.assertEqual(len(self.drops), 6)
        self.run_migrations(*self.drops.values(), backwards=True)
        self.assertEqual(len(self.grant_tables() - kept), 18)

        # An installation that still has grants there.
        for app, row in self.rows.items():
            name = type(row).__name__
            table = self.before(app).get_model(app, f"{name}UserObjectPermission")
            self.assertFalse(table.objects.exists())
            permission = Permission.objects.get(
                codename=f"read_{name.lower()}", content_type__app_label=app
            )
            table.objects.create(
                content_object_id=row.pk,
                user_id=self.reader.pk,
                permission_id=permission.pk,
            )

        self.run_migrations(*self.drops.values())
        self.assertEqual(self.grant_tables(), kept)
        # Nothing is left behind that refers to what had a grant, or to who held one.
        with transaction.atomic():
            for row in (*self.rows.values(), self.reader):
                row.delete()
            connection.check_constraints()

    def test_a_grant_never_counted_as_a_reference(self):
        """``annotations.0107`` runs while the tables exist."""
        self.run_migrations(self.drops["annotations"], backwards=True)
        models = self.before("annotations")
        row = self.rows["annotations"]
        models.get_model(
            "annotations", "AnnotationUserObjectPermission"
        ).objects.create(
            content_object_id=row.pk,
            user_id=self.reader.pk,
            permission_id=Permission.objects.get(codename="read_annotation").pk,
        )
        old = models.get_model("annotations", "Annotation").objects.filter(pk=row.pk)
        self.assertTrue(without_references(old).exists())
