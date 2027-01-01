# Test: cost of citation access checks as the library grows

## Purpose

Shows that the citations of one corpus or document, and the check of a single
citation, cost about the same whether a person can read a few thousand documents
or tens of thousands. Before, `authorization/links.py` loaded the ids of every
readable corpus and document and wrote them into each query, up to eight times.

## Prerequisites

- A migrated test database (any backend test run creates one).
- No data is kept: the script runs inside a transaction and rolls it back.

## Steps

1. Save this as `perf_citations.py` in the repository root.

   ```python
   import sys, time
   from django.contrib.auth import get_user_model
   from django.db import connection, transaction
   from django.test.utils import CaptureQueriesContext
   from opencontractserver.annotations.models import Annotation, AnnotationLabel, CorpusReference
   from opencontractserver.corpuses.models import Corpus
   from opencontractserver.documents.models import Document, DocumentPath
   from opencontractserver.enrichment.services import CorpusReferenceService
   from opencontractserver.tests.helpers import execute_as
   from opencontractserver.types.enums import PermissionTypes
   from opencontractserver.utils.ids import to_global_id

   PANEL = """query ($corpus: ID!, $document: ID) {
     corpusReferences(corpusId: $corpus, documentId: $document) { edges { node { id } } }
   }"""
   DOCUMENTS, CITATIONS = int(sys.argv[-1]), 2_000

   def timed(label, run):
       run()
       start = time.perf_counter()
       with CaptureQueriesContext(connection) as queries:
           run()
       spent, size = time.perf_counter() - start, sum(len(q["sql"]) for q in queries)
       print(f"{label:24s} {spent * 1000:8.1f} ms {size / 1024:8.1f} KB of SQL")

   class Rollback(Exception):
       pass

   try:
       with transaction.atomic():
           owner = get_user_model().objects.create(username="perf-owner")
           label = AnnotationLabel.objects.create(text="OC_REF_LAW", creator=owner)
           Document.objects.bulk_create(
               Document(title=f"d{i}", slug=f"perf-d{i}", creator=owner)
               for i in range(DOCUMENTS)
           )
           Corpus.objects.bulk_create(
               Corpus(title=f"c{i}", slug=f"perf-c{i}", creator=owner)
               for i in range(DOCUMENTS // 50)
           )
           room = Corpus.objects.create(title="room", creator=owner)
           members = list(Document.objects.filter(creator=owner)[:50])
           DocumentPath.objects.bulk_create(
               DocumentPath(document=d, corpus=room, path=f"/{d.pk}", version_number=1,
                            is_current=True, is_deleted=False, creator=owner)
               for d in members
           )
           sources = Annotation.objects.bulk_create(
               Annotation(document=members[i % 50], corpus=room, raw_text=f"s {i}",
                          annotation_label=label, page=1, creator=owner)
               for i in range(CITATIONS)
           )
           rows = CorpusReference.objects.bulk_create(
               CorpusReference(corpus=room, source_annotation=source, reference_type="LAW",
                               canonical_key=f"k:{i}", creator=owner,
                               target_document=members[i % 7], target_corpus=room)
               for i, source in enumerate(sources)
           )
           with connection.cursor() as cursor:
               cursor.execute("ANALYZE")
           references = CorpusReferenceService
           timed("one citation", lambda: rows[0].user_can(owner, PermissionTypes.READ))
           timed("corpus, first 50", lambda: list(references.for_corpus(owner, room.pk)[:50]))
           timed("one document", lambda: list(references.for_document(owner, members[9], room.pk)))
           timed("corpus by source", lambda: list(references.for_corpus_by_source(owner, room.pk)))
           ids = {"corpus": to_global_id("CorpusType", room.pk),
                  "document": to_global_id("DocumentType", members[9].pk)}
           timed("References panel", lambda: execute_as(owner, PANEL, **ids))
           raise Rollback
   except Rollback:
       pass
   ```

2. Run it at two sizes with `DATABASE_URL` pointing at the migrated test
   database (its name is the configured database name prefixed with `test_`).

   ```bash
   DATABASE_URL=postgres://USER:PASSWORD@HOST:5432/test_DBNAME python manage.py shell -c "import sys; sys.argv=['x','5000']; exec(open('perf_citations.py').read())"
   ```

   ```bash
   DATABASE_URL=postgres://USER:PASSWORD@HOST:5432/test_DBNAME python manage.py shell -c "import sys; sys.argv=['x','50000']; exec(open('perf_citations.py').read())"
   ```

## Expected Results

- The SQL is equally long at both sizes, and the timings are within noise.
- Reference numbers from the change to `EXISTS` (PostgreSQL 16):

  | Query | 5,000 documents, before | 50,000, before | 5,000, after | 50,000, after |
  |---|---|---|---|---|
  | One citation | 266 ms, 162 KB | 1366 ms, 1593 KB | 16 ms, 7 KB | 17 ms, 7 KB |
  | Corpus, first 50 | 105 ms, 168 KB | 1376 ms, 1599 KB | 28 ms, 13 KB | 48 ms, 13 KB |
  | One document | 113 ms, 168 KB | 1347 ms, 1599 KB | 30 ms, 13 KB | 30 ms, 13 KB |
  | Corpus by source | 76 ms, 83 KB | 606 ms, 799 KB | 37 ms, 5 KB | 53 ms, 5 KB |
  | References panel (GraphQL) | 619 ms, 656 KB | 5939 ms, 6380 KB | 102 ms, 39 KB | 114 ms, 39 KB |

- Three forms were compared on a larger library (100,000 documents, 2,000
  corpuses, 1,000,000 annotations, 500,000 citations) for someone with grants on
  half of it. `IN (SELECT …)` was the alternative without id lists:

  | Query | Id lists | `IN (SELECT …)` | `EXISTS`, as merged |
  |---|---|---|---|
  | One citation | 1878 ms | 101 ms | 50 ms |
  | Corpus with 250 citations, first 50 | 1948 ms | 486 ms | 120 ms |
  | Corpus with 20,000 citations, first 50 | 2244 ms | 446 ms | 694 ms |
  | Corpus with 20,000 citations, count | 1945 ms | 325 ms | 516 ms |
  | One document | 1867 ms | 528 ms | 105 ms |
  | Wanted authorities, all corpuses | 1402 ms | 600 ms | 916 ms |

- On the same library, the `corpusReferences` query of the References panel:

  | Query | Can read 5,200 documents | Can read half of the library |
  |---|---|---|
  | One document, corpus with 250 citations | 1019 → 109 ms | 8040 → 280 ms |
  | Corpus with 250 citations | 883 → 97 ms | 6788 → 1860 ms |
  | One document, corpus with 20,000 citations | 963 → 128 ms | 7002 → 278 ms |

  The resolver and the hook of the type both apply the rule. The hook must filter the
  rows it is given. Looking them up in a second filtered query cost 1 to 7 s.
- `EXISTS` loses where one query covers very many citations and the person can read
  little. For someone who can read 5,200 documents, counting the 20,000 citations of
  one corpus went from 164 to 462 ms, and the newest citations of a body of law that is
  cited 270,000 times went from 0.3 to 1.2 s.
- The citing annotation is joined already, so its own conditions (a private analysis or
  extract, a wall) are not an `EXISTS` of their own. As one, "One document" went from about
  65 to 150 ms with 5,000 citations and 50,000 documents, and as conditions on the joined
  row it stayed at about 70 ms.
- Such a query should pick its rows before it joins anything. With the joins inside,
  the last example took 12 s instead of 2.2 s for someone who can read half of the
  library (`AuthorityNamespaceService.detail`).

## Cleanup

Delete `perf_citations.py`. The database is unchanged.
