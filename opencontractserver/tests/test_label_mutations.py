"""Tests for GraphQL label/labelset mutations in ``config.graphql.label_mutations``.

Currently focuses on the regression fix for issue #1359 –
``RemoveLabelsFromLabelsetMutation`` previously referenced
``labelset.documents`` (a non-existent attribute), which caused every
invocation to silently fail inside a broad ``except Exception`` swallower.
"""

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import TestCase

from config.graphql.schema import schema
from config.graphql.testing import Client
from opencontractserver.annotations.models import AnnotationLabel, LabelSet
from opencontractserver.corpuses.models import Corpus
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import LabelType, PermissionTypes
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()


class TestContext:
    def __init__(self, user):
        self.user = user


REMOVE_LABELS_MUTATION = """
    mutation RemoveAnnotationLabels($labelIds: [String]!, $labelsetId: String!) {
        removeAnnotationLabelsFromLabelset(
            labelIds: $labelIds
            labelsetId: $labelsetId
        ) {
            ok
            message
        }
    }
"""


CREATE_LABEL_FOR_LABELSET_MUTATION = """
    mutation CreateLabelForLabelset(
        $labelsetId: String!
        $text: String
        $color: String
        $labelType: String
        $icon: String
        $description: String
    ) {
        createAnnotationLabelForLabelset(
            labelsetId: $labelsetId
            text: $text
            color: $color
            labelType: $labelType
            icon: $icon
            description: $description
        ) {
            ok
            message
            objId
        }
    }
"""


class RemoveLabelsFromLabelsetMutationTestCase(TestCase):
    """Regression coverage for issue #1359."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="testuser", password="testpassword"
        )
        self.other_user = User.objects.create_user(
            username="otheruser", password="otherpassword"
        )

        self.client = Client(schema, context_value=TestContext(self.user))
        self.other_client = Client(schema, context_value=TestContext(self.other_user))

        self.labelset = LabelSet.objects.create(
            title="Test Labelset",
            description="Test labelset",
            creator=self.user,
        )
        set_permissions_for_obj_to_user(
            self.user, self.labelset, [PermissionTypes.CRUD]
        )

        self.label_a = AnnotationLabel.objects.create(
            text="Label A",
            label_type=LabelType.SPAN_LABEL,
            color="#FF0000",
            creator=self.user,
        )
        self.label_b = AnnotationLabel.objects.create(
            text="Label B",
            label_type=LabelType.SPAN_LABEL,
            color="#00FF00",
            creator=self.user,
        )
        self.label_c = AnnotationLabel.objects.create(
            text="Label C",
            label_type=LabelType.SPAN_LABEL,
            color="#0000FF",
            creator=self.user,
        )
        self.labelset.annotation_labels.add(self.label_a, self.label_b, self.label_c)

    def test_remove_labels_from_labelset_actually_removes_them(self) -> None:
        """Mutation should remove the specified labels from the labelset M2M."""

        variables = {
            "labelIds": [
                to_global_id("AnnotationLabelType", self.label_a.id),
                to_global_id("AnnotationLabelType", self.label_b.id),
            ],
            "labelsetId": to_global_id("LabelSetType", self.labelset.id),
        }

        result = self.client.execute(REMOVE_LABELS_MUTATION, variables=variables)

        self.assertIsNone(result.get("errors"))
        data = result["data"]["removeAnnotationLabelsFromLabelset"]
        self.assertTrue(
            data["ok"],
            msg=f"Mutation did not succeed. Message: {data['message']}",
        )
        self.assertEqual(data["message"], "Success")

        remaining = set(self.labelset.annotation_labels.values_list("pk", flat=True))
        self.assertEqual(remaining, {self.label_c.pk})

        # Only the M2M link is removed — the labels themselves are not deleted
        self.assertTrue(AnnotationLabel.objects.filter(pk=self.label_a.pk).exists())
        self.assertTrue(AnnotationLabel.objects.filter(pk=self.label_b.pk).exists())

    def test_remove_labels_ignores_ids_not_in_labelset(self) -> None:
        """IDs that are not part of the labelset should be silently ignored."""

        stray = AnnotationLabel.objects.create(
            text="Stray",
            label_type=LabelType.SPAN_LABEL,
            color="#123456",
            creator=self.user,
        )
        variables = {
            "labelIds": [
                to_global_id("AnnotationLabelType", self.label_a.id),
                to_global_id("AnnotationLabelType", stray.id),
            ],
            "labelsetId": to_global_id("LabelSetType", self.labelset.id),
        }

        result = self.client.execute(REMOVE_LABELS_MUTATION, variables=variables)

        self.assertIsNone(result.get("errors"))
        data = result["data"]["removeAnnotationLabelsFromLabelset"]
        self.assertTrue(data["ok"])

        remaining = set(self.labelset.annotation_labels.values_list("pk", flat=True))
        self.assertEqual(remaining, {self.label_b.pk, self.label_c.pk})
        # The stray label is still alive and well
        self.assertTrue(AnnotationLabel.objects.filter(pk=stray.pk).exists())

    def test_remove_labels_rejects_non_owner_non_public(self) -> None:
        """A user who neither owns nor can see the labelset must not mutate it."""

        variables = {
            "labelIds": [to_global_id("AnnotationLabelType", self.label_a.id)],
            "labelsetId": to_global_id("LabelSetType", self.labelset.id),
        }

        result = self.other_client.execute(REMOVE_LABELS_MUTATION, variables=variables)

        self.assertIsNone(result.get("errors"))
        data = result["data"]["removeAnnotationLabelsFromLabelset"]
        self.assertFalse(data["ok"])
        self.assertIn("Error removing label(s) from labelset", data["message"])

        # Nothing should have changed
        remaining = set(self.labelset.annotation_labels.values_list("pk", flat=True))
        self.assertEqual(remaining, {self.label_a.pk, self.label_b.pk, self.label_c.pk})

    def test_remove_labels_empty_list_is_noop(self) -> None:
        """Empty ``labelIds`` should succeed without changing the labelset."""

        variables = {
            "labelIds": [],
            "labelsetId": to_global_id("LabelSetType", self.labelset.id),
        }

        result = self.client.execute(REMOVE_LABELS_MUTATION, variables=variables)

        self.assertIsNone(result.get("errors"))
        data = result["data"]["removeAnnotationLabelsFromLabelset"]
        self.assertTrue(data["ok"])
        remaining = set(self.labelset.annotation_labels.values_list("pk", flat=True))
        self.assertEqual(remaining, {self.label_a.pk, self.label_b.pk, self.label_c.pk})

    def test_remove_labels_rejects_non_owner_even_when_labelset_is_public(self) -> None:
        """``is_public`` grants READ only — it does not grant UPDATE.

        Without an explicit guardian UPDATE grant a non-creator must not be
        able to mutate the labelset's membership, regardless of ``is_public``.
        """

        self.labelset.is_public = True
        self.labelset.save()

        variables = {
            "labelIds": [to_global_id("AnnotationLabelType", self.label_a.id)],
            "labelsetId": to_global_id("LabelSetType", self.labelset.id),
        }

        result = self.other_client.execute(REMOVE_LABELS_MUTATION, variables=variables)

        self.assertIsNone(result.get("errors"))
        data = result["data"]["removeAnnotationLabelsFromLabelset"]
        self.assertFalse(data["ok"])
        self.assertIn("Error removing label(s) from labelset", data["message"])

        # Nothing should have changed
        remaining = set(self.labelset.annotation_labels.values_list("pk", flat=True))
        self.assertEqual(remaining, {self.label_a.pk, self.label_b.pk, self.label_c.pk})

    def test_remove_labels_allows_non_owner_with_explicit_update_permission(
        self,
    ) -> None:
        """A non-creator with READ+UPDATE on the labelset may remove labels.

        Phase D (#1658) rule: READ is a precondition for UPDATE. The
        mutation now routes the LabelSet lookup through
        ``get_or_none`` (READ filter) before checking UPDATE,
        so a collaborator granted UPDATE without READ no longer qualifies.
        """

        set_permissions_for_obj_to_user(
            self.other_user,
            self.labelset,
            [PermissionTypes.READ, PermissionTypes.UPDATE],
        )

        variables = {
            "labelIds": [to_global_id("AnnotationLabelType", self.label_a.id)],
            "labelsetId": to_global_id("LabelSetType", self.labelset.id),
        }

        result = self.other_client.execute(REMOVE_LABELS_MUTATION, variables=variables)

        self.assertIsNone(result.get("errors"))
        data = result["data"]["removeAnnotationLabelsFromLabelset"]
        self.assertTrue(
            data["ok"],
            msg=f"Mutation did not succeed. Message: {data['message']}",
        )
        remaining = set(self.labelset.annotation_labels.values_list("pk", flat=True))
        self.assertEqual(remaining, {self.label_b.pk, self.label_c.pk})


class CreateLabelForLabelsetMutationTestCase(TestCase):
    """Coverage for ``CreateLabelForLabelsetMutation`` permission gating.

    The mutation moved from creator-only to guardian-permission-based, so we
    pin the four cases reviewers asked for: creator happy path, non-creator
    rejection, ``is_public`` is not enough, and explicit ``UPDATE`` works.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="testuser", password="testpassword"
        )
        self.other_user = User.objects.create_user(
            username="otheruser", password="otherpassword"
        )

        self.client = Client(schema, context_value=TestContext(self.user))
        self.other_client = Client(schema, context_value=TestContext(self.other_user))

        self.labelset = LabelSet.objects.create(
            title="Test Labelset",
            description="Test labelset",
            creator=self.user,
        )
        set_permissions_for_obj_to_user(
            self.user, self.labelset, [PermissionTypes.CRUD]
        )

    def _create_variables(self, text: str = "New Label") -> dict:
        return {
            "labelsetId": to_global_id("LabelSetType", self.labelset.id),
            "text": text,
            "color": "#ABCDEF",
            "labelType": LabelType.SPAN_LABEL,
        }

    def test_creator_can_create_label(self) -> None:
        """Regression guard: the creator's happy path still works."""

        result = self.client.execute(
            CREATE_LABEL_FOR_LABELSET_MUTATION,
            variables=self._create_variables("Creator Label"),
        )

        self.assertIsNone(result.get("errors"))
        data = result["data"]["createAnnotationLabelForLabelset"]
        self.assertTrue(
            data["ok"],
            msg=f"Mutation did not succeed. Message: {data['message']}",
        )
        self.assertEqual(data["message"], "SUCCESS")
        self.assertIsNotNone(data["objId"])
        self.assertEqual(self.labelset.annotation_labels.count(), 1)
        self.assertEqual(self.labelset.annotation_labels.first().text, "Creator Label")

    def test_it_creates_what_was_asked_for(self) -> None:
        answer = execute_as(
            self.user,
            CREATE_LABEL_FOR_LABELSET_MUTATION,
            **{
                **self._create_variables(" Governing law "),
                "icon": "gavel",
                "description": "Which law applies",
            },
        )["createAnnotationLabelForLabelset"]

        self.assertTrue(answer["ok"], answer["message"])
        label = self.labelset.annotation_labels.get()
        self.assertEqual(label.creator, self.user)
        self.assertEqual(
            (label.text, label.label_type, label.color, label.icon, label.description),
            ("Governing law", "SPAN_LABEL", "#ABCDEF", "gavel", "Which law applies"),
        )

    def test_non_owner_without_permission_is_rejected(self) -> None:
        """A user with no permission on the labelset cannot add labels."""

        result = self.other_client.execute(
            CREATE_LABEL_FOR_LABELSET_MUTATION,
            variables=self._create_variables("Should Not Exist"),
        )

        self.assertIsNone(result.get("errors"))
        data = result["data"]["createAnnotationLabelForLabelset"]
        self.assertFalse(data["ok"])
        self.assertEqual(self.labelset.annotation_labels.count(), 0)
        # No orphan AnnotationLabel should leak when the caller is unauthorized
        self.assertFalse(
            AnnotationLabel.objects.filter(text="Should Not Exist").exists()
        )

    def test_non_owner_rejected_even_when_labelset_is_public(self) -> None:
        """``is_public`` is READ-only and must not grant CREATE rights."""

        self.labelset.is_public = True
        self.labelset.save()

        result = self.other_client.execute(
            CREATE_LABEL_FOR_LABELSET_MUTATION,
            variables=self._create_variables("Public Should Not Help"),
        )

        self.assertIsNone(result.get("errors"))
        data = result["data"]["createAnnotationLabelForLabelset"]
        self.assertFalse(data["ok"])
        self.assertEqual(self.labelset.annotation_labels.count(), 0)
        self.assertFalse(
            AnnotationLabel.objects.filter(text="Public Should Not Help").exists()
        )

    def test_non_owner_with_explicit_update_permission_can_create(self) -> None:
        """A collaborator with READ+UPDATE on the labelset may add labels.

        Phase D (#1658) rule: READ is a precondition for UPDATE.
        """

        set_permissions_for_obj_to_user(
            self.other_user,
            self.labelset,
            [PermissionTypes.READ, PermissionTypes.UPDATE],
        )

        result = self.other_client.execute(
            CREATE_LABEL_FOR_LABELSET_MUTATION,
            variables=self._create_variables("Collaborator Label"),
        )

        self.assertIsNone(result.get("errors"))
        data = result["data"]["createAnnotationLabelForLabelset"]
        self.assertTrue(
            data["ok"],
            msg=f"Mutation did not succeed. Message: {data['message']}",
        )
        self.assertEqual(self.labelset.annotation_labels.count(), 1)
        new_label = self.labelset.annotation_labels.first()
        self.assertEqual(new_label.text, "Collaborator Label")
        self.assertEqual(new_label.creator_id, self.other_user.id)

    def test_blank_text_is_rejected(self) -> None:
        """An empty/whitespace ``text`` must NOT silently fall back to the
        ``"Text Label"`` model default — clients should see a validation error.
        """

        result = self.client.execute(
            CREATE_LABEL_FOR_LABELSET_MUTATION,
            variables=self._create_variables("   "),
        )

        self.assertIsNone(result.get("errors"))
        data = result["data"]["createAnnotationLabelForLabelset"]
        self.assertFalse(data["ok"])
        self.assertIn("blank", data["message"].lower())
        self.assertEqual(self.labelset.annotation_labels.count(), 0)

    def test_values_that_no_label_can_have_are_rejected(self) -> None:
        # A migration makes labels for the default label set.
        AnnotationLabel.objects.all().delete()
        for reason, values in {
            "Invalid color": {"color": "red;}"},
            "label_type": {"labelType": "METADATA_LABEL"},
            "128 characters": {"text": "x" * 129},
        }.items():
            with self.subTest(reason):
                answer = execute_as(
                    self.user,
                    CREATE_LABEL_FOR_LABELSET_MUTATION,
                    **{**self._create_variables(), **values},
                )["createAnnotationLabelForLabelset"]
                self.assertFalse(answer["ok"])
                self.assertIn(reason, answer["message"])
        self.assertFalse(self.labelset.annotation_labels.exists())
        self.assertFalse(AnnotationLabel.objects.exists())

    def test_omitted_text_is_rejected(self) -> None:
        """A client that omits ``text`` entirely must NOT receive a
        ``"Text Label"`` row by default — the model default is hidden
        behind a required-field guard.
        """
        # GraphQL doesn't support omitting an argument from variables,
        # but the resolver default is ``text=None``; build a custom
        # variables dict that simulates the omission by passing None
        # via JSON null (the GraphQL coercion that sends ``null`` for an
        # unsupplied optional argument).
        variables = self._create_variables("placeholder")
        variables["text"] = None

        result = self.client.execute(
            CREATE_LABEL_FOR_LABELSET_MUTATION,
            variables=variables,
        )

        self.assertIsNone(result.get("errors"))
        data = result["data"]["createAnnotationLabelForLabelset"]
        self.assertFalse(data["ok"])
        self.assertIn("blank", data["message"].lower())
        self.assertEqual(self.labelset.annotation_labels.count(), 0)
        self.assertFalse(AnnotationLabel.objects.filter(text="Text Label").exists())

    def test_permission_denied_message_does_not_leak_validation_state(
        self,
    ) -> None:
        """A non-owner caller hitting validation should still get the
        same generic 404-style denial as if the labelset didn't exist —
        the permission check runs FIRST so blank-text vs
        permission-denied are indistinguishable to outsiders.
        """
        # ``other_user`` has no permission on ``self.labelset``.  Send
        # an *invalid* mutation (blank text) — the response must look
        # like a "does not exist", NOT like "blank text".
        variables = self._create_variables("   ")

        result = self.other_client.execute(
            CREATE_LABEL_FOR_LABELSET_MUTATION,
            variables=variables,
        )

        self.assertIsNone(result.get("errors"))
        data = result["data"]["createAnnotationLabelForLabelset"]
        self.assertFalse(data["ok"])
        # Must NOT mention "blank" — that would leak that the caller's
        # request was structurally valid but rejected by permission.
        self.assertNotIn("blank", data["message"].lower())
        self.assertIn("does not exist", data["message"].lower())

    def test_nonexistent_labelset_returns_same_not_found_message(self) -> None:
        """A valid relay-encoded ID for a PK that does not exist must
        produce the same not-found response as a permission denial,
        pinning the IDOR-safe behaviour against future refactors.
        """
        variables = self._create_variables("Should Not Be Created")
        variables["labelsetId"] = to_global_id("LabelSetType", 999_999)

        result = self.client.execute(
            CREATE_LABEL_FOR_LABELSET_MUTATION,
            variables=variables,
        )

        self.assertIsNone(result.get("errors"))
        data = result["data"]["createAnnotationLabelForLabelset"]
        self.assertFalse(data["ok"])
        self.assertIn("does not exist", data["message"].lower())
        self.assertFalse(
            AnnotationLabel.objects.filter(text="Should Not Be Created").exists()
        )


class CreateLabelMutationTestCase(TestCase):
    """``createAnnotationLabel`` makes a label that is in no label set yet."""

    MUTATION = """
        mutation ($text: String, $type: String, $color: String, $icon: String,
                  $description: String) {
          createAnnotationLabel(text: $text, type: $type, color: $color, icon: $icon,
                                description: $description) { ok message objId }
        }
    """

    def setUp(self) -> None:
        # A migration makes labels for the default label set.
        AnnotationLabel.objects.all().delete()
        self.other = User.objects.create_user(username="other", password="x")
        self.user = User.objects.create_user(username="author", password="x")

    def create(self, **values) -> dict:
        return execute_as(self.user, self.MUTATION, **values)["createAnnotationLabel"]

    def test_it_creates_what_was_asked_for(self) -> None:
        answer = self.create(
            text="Termination",
            type=LabelType.DOC_TYPE_LABEL,
            color="#ABCDEF",
            icon="gavel",
            description="Ends the contract",
        )

        self.assertTrue(answer["ok"], answer["message"])
        label = AnnotationLabel.objects.get()
        self.assertEqual(answer["objId"], to_global_id("AnnotationLabelType", label.pk))
        self.assertEqual(label.creator, self.user)
        self.assertEqual(
            (label.text, label.label_type, label.color, label.icon, label.description),
            ("Termination", "DOC_TYPE_LABEL", "#ABCDEF", "gavel", "Ends the contract"),
        )
        self.assertFalse(label.is_public or label.read_only)

    def test_the_text_is_enough(self) -> None:
        answer = self.create(text="Governing law", color="", icon="", type="")

        self.assertTrue(answer["ok"], answer["message"])
        label = AnnotationLabel.objects.get()
        self.assertEqual(
            (label.label_type, label.color, label.icon),
            ("TOKEN_LABEL", "#05313d", "tags"),
        )

    def test_the_author_can_use_the_label_and_others_cannot_see_it(self) -> None:
        label_id = self.create(text="Mine")["objId"]
        query = "query ($id: ID!) { annotationLabel(id: $id) { text } }"

        self.assertEqual(
            execute_as(self.user, query, id=label_id)["annotationLabel"],
            {"text": "Mine"},
        )
        with self.assertRaisesMessage(AssertionError, "does not exist"):
            execute_as(self.other, query, id=label_id)

        changed = execute_as(
            self.user,
            """mutation ($id: String!) {
              updateAnnotationLabel(id: $id, text: "Still mine") { ok message }
            }""",
            id=label_id,
        )["updateAnnotationLabel"]
        self.assertTrue(changed["ok"], changed["message"])

    def test_it_refuses_values_that_no_label_can_have(self) -> None:
        for reason, values in {
            "blank": {"text": "  "},
            "cannot be blank": {"type": LabelType.SPAN_LABEL},
            "Invalid color": {"text": "Red", "color": "red;}"},
            "label_type": {"text": "Odd", "type": "METADATA_LABEL"},
            "128 characters": {"text": "x" * 129},
        }.items():
            with self.subTest(reason):
                answer = self.create(**values)
                self.assertFalse(answer["ok"])
                self.assertIn(reason, answer["message"])
                self.assertIsNone(answer["objId"])
        self.assertFalse(AnnotationLabel.objects.exists())

    def test_visitors_are_refused(self) -> None:
        with self.assertRaisesMessage(AssertionError, "permission"):
            execute_as(AnonymousUser(), self.MUTATION, text="Anyone")
        self.assertFalse(AnnotationLabel.objects.exists())


class RefusedLabelValuesTestCase(TestCase):
    """Every mutation that saves a label refuses the same values."""

    MUTATIONS = {
        "createAnnotationLabel": """
            mutation ($text: String, $type: String, $color: String, $icon: String) {
              answer: createAnnotationLabel(
                text: $text, type: $type, color: $color, icon: $icon
              ) { ok message }
            }
        """,
        "createAnnotationLabelForLabelset": """
            mutation ($target: String!, $text: String, $type: String, $color: String,
                      $icon: String) {
              answer: createAnnotationLabelForLabelset(
                labelsetId: $target, text: $text, labelType: $type, color: $color,
                icon: $icon
              ) { ok message }
            }
        """,
        "smartLabelSearchOrCreate": """
            mutation ($target: String!, $text: String!, $type: String!, $color: String,
                      $icon: String) {
              answer: smartLabelSearchOrCreate(
                corpusId: $target, searchTerm: $text, labelType: $type, color: $color,
                icon: $icon, createIfNotFound: true
              ) { ok message }
            }
        """,
        "updateAnnotationLabel": """
            mutation ($target: String!, $text: String, $type: String, $color: String,
                      $icon: String) {
              answer: updateAnnotationLabel(
                id: $target, text: $text, labelType: $type, color: $color, icon: $icon
              ) { ok message }
            }
        """,
    }
    VALID = {
        "text": "Governing law",
        "type": "SPAN_LABEL",
        "color": "#ABCDEF",
        "icon": "gavel",
    }

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="author", password="x")
        self.labelset = LabelSet.objects.create(title="Terms", creator=self.user)
        self.corpus = Corpus.objects.create(
            title="Matter", creator=self.user, label_set=self.labelset
        )
        self.label = AnnotationLabel.objects.create(
            text="Party", label_type="TOKEN_LABEL", color="gray", creator=self.user
        )
        self.targets = {
            "createAnnotationLabelForLabelset": to_global_id(
                "LabelSetType", self.labelset.pk
            ),
            "smartLabelSearchOrCreate": to_global_id("CorpusType", self.corpus.pk),
            "updateAnnotationLabel": to_global_id("AnnotationLabelType", self.label.pk),
        }

    def save(self, mutation: str, **values) -> dict:
        variables = {**self.VALID, **values}
        if mutation in self.targets:
            variables["target"] = self.targets[mutation]
        return execute_as(self.user, self.MUTATIONS[mutation], **variables)["answer"]

    def labels(self) -> list[tuple]:
        """The labels of the user. A database can also hold the default labels."""
        return list(
            AnnotationLabel.objects.filter(creator=self.user)
            .order_by("pk")
            .values_list("text", "label_type", "color", "icon")
        )

    def test_the_same_values_are_refused_and_named(self) -> None:
        for mutation in self.MUTATIONS:
            for reason, values in {
                "cannot be blank": {"text": "   "},
                "text: Ensure this field has no more than 128": {"text": "x" * 129},
                '"BAD" is not a valid choice': {"type": "BAD"},
                "Invalid color format 'red;}'": {"color": "red;}"},
                "Invalid color format 'red'": {"color": "red"},
                "icon: Ensure this field has no more than 128": {"icon": "x" * 129},
            }.items():
                with self.subTest(mutation=mutation, reason=reason):
                    before = self.labels()
                    answer = self.save(mutation, **values)
                    self.assertFalse(answer["ok"])
                    self.assertIn(reason, answer["message"])
                    self.assertEqual(self.labels(), before)

    def test_the_same_values_are_saved(self) -> None:
        """Values at the limits, and spaces around the text that are removed."""
        text = "x" * 128
        saved = (text, "SPAN_LABEL", "#ABCDEF80", "gavel")
        for mutation in self.MUTATIONS:
            with self.subTest(mutation=mutation):
                AnnotationLabel.objects.filter(creator=self.user).exclude(
                    pk=self.label.pk
                ).delete()
                answer = self.save(mutation, text=f"  {text} ", color="#ABCDEF80")
                self.assertTrue(answer["ok"], answer["message"])
                self.assertIn(saved, self.labels())

    def test_a_label_with_a_named_color_can_be_renamed(self) -> None:
        """Parsers and imports store "gray". Only a new color has to be a hex code."""
        answer = execute_as(
            self.user,
            """mutation ($id: String!) {
              updateAnnotationLabel(id: $id, text: "Signatory") { ok message }
            }""",
            id=self.targets["updateAnnotationLabel"],
        )["updateAnnotationLabel"]

        self.assertTrue(answer["ok"], answer["message"])
        self.label.refresh_from_db()
        self.assertEqual((self.label.text, self.label.color), ("Signatory", "gray"))
