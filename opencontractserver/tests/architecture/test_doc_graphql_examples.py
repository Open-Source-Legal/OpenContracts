"""Every GraphQL example in ``DOCS`` can be sent to the API as it stands.

Examples outlived the API they described: they asked for queries that were never built,
and for fields that were gone. Each ``graphql`` block, and each ``gql`` template in a
block of another language, is validated against the golden schema, which
``test_schema_parity.py`` keeps equal to the served one.

A block that only declares types fails too. ``schema.graphql`` has those, so point there.

``DOCS`` is every document under ``docs/``, except for the plans and release notes in
``OF_ANOTHER_TIME``. Those describe an API that somebody had in mind, or that was there at
a release, and are right to keep it. A new guide is covered without being listed.
"""

import re
from pathlib import Path

from django.test import SimpleTestCase
from graphql import GraphQLSchema, GraphQLSyntaxError, build_schema, parse, validate

ROOT = Path(__file__).resolve().parents[3]
SCHEMA = ROOT / "config/graphql/schema.graphql"
OF_ANOTHER_TIME = (
    "docs/architecture/FRONTEND_VERSIONING_UI_PLAN.md",
    "docs/features/agent_mentions_implementation_plan.md",
    "docs/plans",
    "docs/refactor_plans",
    "docs/releases",
)
DOCS = [
    doc
    for doc in sorted((ROOT / "docs").rglob("*.md"))
    if not any(doc.is_relative_to(ROOT / path) for path in OF_ANOTHER_TIME)
]

EXAMPLE = re.compile(
    r"^[ \t]*```(?:graphql|gql)\b[^\n]*\n(?P<block>.*?)^[ \t]*```"
    r"|\bgql`(?P<template>[^`]*)`",
    re.DOTALL | re.MULTILINE,
)


def examples(text):
    """Each example of a document, with the number of the line it starts at."""
    for match in EXAMPLE.finditer(text):
        line = text.count("\n", 0, match.start()) + 1
        yield line, match["block"] or match["template"] or ""


def problems(schema, text):
    """What the API would refuse, as ``line: message``."""
    for line, example in examples(text):
        try:
            found = [error.message for error in validate(schema, parse(example))]
        except GraphQLSyntaxError as error:
            found = [error.message]
        for message in found:
            yield f"{line}: {message}"


class DocGraphQLExamplesTests(SimpleTestCase):
    schema: GraphQLSchema

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.schema = build_schema(SCHEMA.read_text(encoding="utf-8"))

    def test_every_example_is_valid(self):
        checked = 0
        for doc in DOCS:
            text = doc.read_text(encoding="utf-8")
            checked += len(list(examples(text)))
            with self.subTest(doc=doc.relative_to(ROOT).as_posix()):
                self.assertEqual(list(problems(self.schema, text)), [])
        self.assertGreater(checked, 0, "no examples found")

    def test_what_is_left_out_exists(self):
        gone = [path for path in OF_ANOTHER_TIME if not (ROOT / path).exists()]
        self.assertEqual(gone, [])

    def test_an_invalid_example_is_found(self):
        text = """\
```graphql
query { unreadNotificationCount }
```

```graphql
mutation Vote($id: ID!) { voteMessage(messageId: $id, voteType: "upvote") { ok } }
```

1. In a list:

   ```graphql
   query { userReputation }
   ```

```graphql
type MessageType { id: ID! }
```

```graphql
query {
```

```typescript
const PIN = gql`mutation { pinThread(conversationId: "1") { pinned } }`;
```

```python
query = "query { nothing }"
```
"""
        found = list(problems(self.schema, text))
        self.assertEqual(
            [problem.partition(":")[0] for problem in found],
            ["5", "11", "15", "19", "24"],
            found,
        )
