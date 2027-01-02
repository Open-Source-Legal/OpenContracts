# Test: cost of the retrieval scope as the number of corpora grows

## Purpose

Shows that a permission-filtered annotation query costs the same whether the
installation holds a few corpora or tens of thousands. Before
`authorization/standard.py::rows_by_own_rights`, every corpus permission subquery
carried the recursive tree query that `Corpus.objects` adds to order its rows,
so the cost grew with the size of the corpus table.

## Prerequisites

- A migrated test database (any backend test run creates one).
- No data is kept: the script runs inside a transaction and rolls it back.

## Steps

1. Save this as `perf_retrieval.py` in the repository root.

   ```python
   import hashlib, sys, time
   from django.db import connection, transaction
   from django.contrib.auth import get_user_model
   from opencontractserver.annotations.models import Annotation, StructuralAnnotationSet
   from opencontractserver.annotations.services import AnnotationService
   from opencontractserver.corpuses.models import Corpus
   from opencontractserver.documents.models import Document, DocumentPath
   from opencontractserver.shared.services import BaseService

   CORPORA = int(sys.argv[-1])

   def timed(label, queryset):
       sql, params = queryset.query.sql_with_params()
       best = float("inf")
       with connection.cursor() as cursor:
           for _ in range(5):
               start = time.perf_counter()
               cursor.execute(sql, params)
               cursor.fetchall()
               best = min(best, time.perf_counter() - start)
       print(f"{label:36s} {best * 1000:8.1f} ms")

   class Rollback(Exception):
       pass

   try:
       with transaction.atomic():
           User = get_user_model()
           owner = User.objects.create(username="perf-owner")
           other = User.objects.create(username="perf-other")
           Corpus.objects.bulk_create(
               Corpus(title=f"c{i}", creator=other, slug=f"perf-c{i}")
               for i in range(CORPORA)
           )
           room = Corpus.objects.create(title="room", creator=owner)
           for i in range(200):
               shared = StructuralAnnotationSet.objects.create(
                   content_hash=hashlib.sha256(f"perf{i}".encode()).hexdigest(),
                   creator=owner, parser_name="t", parser_version="1",
               )
               document = Document.objects.create(
                   title=f"d{i}", creator=owner, structural_annotation_set=shared
               )
               DocumentPath.objects.create(
                   document=document, corpus=room, path=f"/{i}", version_number=1,
                   is_current=True, is_deleted=False, creator=owner,
               )
               Annotation.objects.bulk_create(
                   Annotation(structural_set=shared, structural=True,
                              raw_text=f"clause {n}", creator=owner, page=1)
                   for n in range(100)
               )
           with connection.cursor() as cursor:
               cursor.execute("ANALYZE")
           scoped = BaseService.filter_retrievable(Annotation, owner, corpus_id=room.pk)
           timed("retrieval scope, one corpus", scoped[:50])
           timed("retrieval scope, everywhere", BaseService.filter_retrievable(Annotation, owner)[:50])
           timed("corpus annotation listing", AnnotationService.get_corpus_annotations(room.pk, owner)[:50])
           raise Rollback
   except Rollback:
       pass
   ```

2. Run it at two sizes with `DATABASE_URL` pointing at the migrated test
   database (its name is the configured database name prefixed with `test_`).

   ```bash
   DATABASE_URL=postgres://USER:PASSWORD@HOST:5432/test_DBNAME python manage.py shell -c "import sys; sys.argv=['x','5000']; exec(open('perf_retrieval.py').read())"
   ```

   ```bash
   DATABASE_URL=postgres://USER:PASSWORD@HOST:5432/test_DBNAME python manage.py shell -c "import sys; sys.argv=['x','50000']; exec(open('perf_retrieval.py').read())"
   ```

## Expected Results

- The three timings at 50,000 corpora are within noise of those at 5,000.
- Reference numbers from the change that added `rows_by_own_rights`
  (PostgreSQL 16, 200 documents, 20,000 annotations, top 50 rows):

  | Query | 5,000 corpora, before | 5,000, after | 50,000, after |
  |---|---|---|---|
  | Retrieval scope, one corpus | 17.6 ms | 4.6 ms | 4.0 ms |
  | Corpus annotation listing | 13.6 ms | 2.7 ms | 2.8 ms |
  | Retrieval scope, everywhere | 2.9 ms | 3.0 ms | 3.0 ms |

- A failure looks like the "one corpus" and "listing" rows growing roughly
  tenfold between the two runs.

## Cleanup

Delete `perf_retrieval.py`. The database is unchanged.
