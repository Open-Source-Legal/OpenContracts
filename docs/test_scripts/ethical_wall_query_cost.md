# Test: cost of a list for somebody behind an ethical wall

## Purpose

Shows what it takes to put a query together for a person whom a wall concerns. A request
looks up which walls those are once, and finds the rows behind them model by model
(`opencontractserver/shared/services/authorization/ethical_walls.py::_rows_behind`). One
query that asked for the walls, the parents of a row and their parents took Django longer
to build than the database to answer.

## Prerequisites

- PostgreSQL 16 and an empty, migrated database. The script fills it with 240 corpuses,
  7,200 documents and 216,000 annotations, in about a minute.
- Nothing else running: the numbers are about the processor.

## Steps

1. Save this as `wall_cost.py` in the repository root.

   ```python
   import hashlib, logging, random, statistics, time
   from types import SimpleNamespace

   from django.contrib.auth.models import Group, Permission
   from django.db import connection
   from django.test.utils import CaptureQueriesContext
   from walls import barriers
   from walls.models import Wall

   from opencontractserver.annotations.models import Annotation, StructuralAnnotationSet
   from opencontractserver.conversations.models import ChatMessage
   from opencontractserver.corpuses.models import Corpus, CorpusGroupObjectPermission, CorpusUserObjectPermission
   from opencontractserver.documents.models import Document, DocumentPath, DocumentUserObjectPermission
   from opencontractserver.extracts.models import Datacell
   from opencontractserver.shared.request_memo import answering
   from opencontractserver.shared.services.base import BaseService
   from opencontractserver.users.models import User

   logging.disable(logging.CRITICAL)
   draw = random.Random(7)

   def fill():
       users = User.objects.bulk_create(User(username=f"b{i}", slug=f"b{i}") for i in range(60))
       groups = Group.objects.bulk_create(Group(name=f"g{i}") for i in range(10))
       for user in users:
           user.groups.add(*draw.sample(groups, 3))
       can = {p.codename: p for p in Permission.objects.all()}
       corpuses = Corpus.objects.bulk_create(
           Corpus(title=f"M{i}", slug=f"m{i}", creator=users[i % 60], is_public=i % 20 == 0) for i in range(240)
       )
       names = ("read_corpus", "update_corpus", "create_corpus", "remove_corpus")
       CorpusUserObjectPermission.objects.bulk_create([
           CorpusUserObjectPermission(content_object=c, user=u, permission=can[name])
           for c in corpuses for u in draw.sample(users, 8) for name in names[: draw.choice([1, 2, 4])]
       ])
       CorpusGroupObjectPermission.objects.bulk_create([
           CorpusGroupObjectPermission(content_object=c, group=draw.choice(groups), permission=can["read_corpus"])
           for c in corpuses
       ])
       for c in corpuses:
           by = {"creator": c.creator}
           sets = StructuralAnnotationSet.objects.bulk_create(
               StructuralAnnotationSet(content_hash=hashlib.sha256(f"{c.pk}-{d}".encode()).hexdigest(), **by)
               for d in range(30)
           )
           documents = Document.objects.bulk_create(
               Document(title=f"{c.title}-{d}", slug=f"{c.slug}-{d}", is_public=c.is_public,
                        structural_annotation_set=sets[d], **by)
               for d in range(30)
           )
           DocumentPath.objects.bulk_create(
               DocumentPath(document=d, corpus=c, path=f"/{d.slug}", version_number=1,
                            is_current=True, is_deleted=False, **by)
               for d in documents
           )
           DocumentUserObjectPermission.objects.bulk_create([
               DocumentUserObjectPermission(content_object=d, user=u, permission=can[name])
               for d in documents for u in draw.sample(users, 4) for name in ("read_document", "update_document")
           ])
           Annotation.objects.bulk_create([
               *(Annotation(document=d, corpus=c, raw_text="t", page=1, creator=draw.choice(users))
                 for d in documents for _ in range(10)),
               *(Annotation(structural_set=s, structural=True, raw_text="s", page=1, **by)
                 for s in sets for _ in range(20)),
           ])
       with connection.cursor() as cursor:
           cursor.execute("VACUUM ANALYZE")

   if not User.objects.filter(username="b0").exists():
       fill()
   reader = User.objects.get(username="b5")
   others = list(Corpus.objects.exclude(creator=reader).order_by("pk")[10:14])
   Wall.objects.all().delete()
   barriers.restrict("Bench", objects=others, parties=[User.objects.get(username="b1")])

   print(Annotation.objects.count(), "annotations")
   for model in (Document, Annotation, ChatMessage, Datacell):
       times = []
       for _ in range(25):
           with answering(SimpleNamespace()):
               start = time.perf_counter()
               BaseService.filter_visible(model, reader).query.sql_with_params()
               times.append((time.perf_counter() - start) * 1000)
       with answering(SimpleNamespace()), CaptureQueriesContext(connection) as queries:
           BaseService.filter_visible(model, reader).query.sql_with_params()
       print(f"{model.__name__:12s} {statistics.median(times):6.1f} ms, {len(queries)} queries")
   ```

2. Run it, with `DATABASE_URL` pointing at that database.

   ```bash
   WALLS_ENFORCE_WALLS=true python manage.py shell -c "exec(open('wall_cost.py').read())"
   ```

## Expected Results

Building the list of annotations takes **less than 40 ms**. Measured on 4 cores with
PostgreSQL 16, for somebody outside a wall around 4 corpuses:

| List | Before | Now |
|---|---|---|
| Documents | 24 ms | 11 ms |
| Annotations | 113 ms | 28 ms |
| Messages | 103 ms | 22 ms |
| Cells of extracts | 108 ms | 26 ms |

`opencontractserver/tests/permissioning/test_wall_lookups.py` keeps the shape of these
queries without a clock: no query about rows asks for the walls of a person again.

## Cleanup

Delete `wall_cost.py` and drop the database.
