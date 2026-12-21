# Test: cost of message search under the shared discussion rule

## Purpose

Shows what it costs for message search to read the same rule as the message
listing (`BaseService.filter_visible(ChatMessage, user)`) instead of the
narrower "messages in conversations I can open" it used before.

## Prerequisites

- A migrated test database (any backend test run creates one).
- No data is kept: the script runs inside a transaction and rolls it back.

## Steps

1. Save this as `perf_messages.py` in the repository root. "before" is the
   scope the store built by hand; "after" is the shared rule.

   ```python
   import sys, time
   from django.db import connection, transaction
   from django.contrib.auth import get_user_model
   from opencontractserver.annotations.models import Embedding
   from opencontractserver.conversations.models import ChatMessage, Conversation
   from opencontractserver.corpuses.models import Corpus
   from opencontractserver.shared.services import BaseService
   from opencontractserver.tests import embedding_fixtures
   from opencontractserver.types.enums import PermissionTypes
   from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

   THREADS = int(sys.argv[-1])
   VECTOR = [0.5] * 384

   def timed(label, queryset):
       sql, params = queryset.query.sql_with_params()
       best = float("inf")
       with connection.cursor() as cursor:
           for _ in range(5):
               start = time.perf_counter()
               cursor.execute(sql, params)
               rows = cursor.fetchall()
               best = min(best, time.perf_counter() - start)
       print(f"{label:44s} {best * 1000:8.1f} ms  ({len(rows)} rows)")

   class Rollback(Exception):
       pass

   try:
       with transaction.atomic():
           User = get_user_model()
           owner = User.objects.create(username="perf-owner")
           reader = User.objects.create(username="perf-reader")
           path = embedding_fixtures.PATH
           config = embedding_fixtures.fingerprint(path)
           corpora = Corpus.objects.bulk_create(
               Corpus(title=f"c{i}", creator=owner, slug=f"perf-m{i}") for i in range(THREADS)
           )
           # The reader may open one corpus in ten.
           for corpus in corpora[::10]:
               set_permissions_for_obj_to_user(reader, corpus, [PermissionTypes.READ])
           threads = Conversation.objects.bulk_create(
               Conversation(title=f"t{i}", creator=owner, chat_with_corpus=c, conversation_type="thread")
               for i, c in enumerate(corpora)
           )
           messages = ChatMessage.objects.bulk_create(
               ChatMessage(conversation=t, creator=owner if n else reader, msg_type="HUMAN", content=f"m{n}")
               for t in threads for n in range(10)
           )
           Embedding.objects.bulk_create(
               Embedding(message=m, embedder_path=path, configuration=config, vector_384=VECTOR, creator=owner)
               for m in messages
           )
           with connection.cursor() as cursor:
               cursor.execute("ANALYZE")
           print(f"{THREADS} threads, {len(messages)} messages")
           for who in (reader, owner):
               old = ChatMessage.objects.filter(
                   conversation__in=BaseService.filter_visible(Conversation, who)
               )
               new = BaseService.filter_visible(ChatMessage, who)
               for label, rows in (("before", old), ("after", new)):
                   timed(
                       f"{who.username} everywhere, {label}",
                       rows.search_by_embedding(VECTOR, path, top_k=50),
                   )
                   timed(
                       f"{who.username} one corpus, {label}",
                       rows.filter(conversation__chat_with_corpus_id=corpora[0].pk).search_by_embedding(VECTOR, path, top_k=50),
                   )
                   timed(
                       f"{who.username} one thread, {label}",
                       rows.filter(conversation_id=threads[0].pk).search_by_embedding(VECTOR, path, top_k=50),
                   )
           raise Rollback
   except Rollback:
       pass
   ```

2. Run it with `DATABASE_URL` pointing at the migrated test database (its name
   is the configured database name prefixed with `test_`).

   ```bash
   DATABASE_URL=postgres://USER:PASSWORD@HOST:5432/test_DBNAME python manage.py shell -c "import sys; sys.argv=['x','5000']; exec(open('perf_messages.py').read())"
   ```

## Expected Results

- Searches scoped to one corpus or one thread cost the same before and after.
- The unscoped search is slower after and returns every row asked for. Before,
  it ranked through the approximate vector index and filtered afterwards, so a
  reader with partial access received fewer rows than requested.
- Reference numbers (PostgreSQL 16, pgvector 0.6, 5,000 threads, 50,000
  messages, top 50, a reader who can open one corpus in ten):

  | Search | Before | After |
  |---|---|---|
  | One corpus | 5.0 ms, 10 of 10 rows | 5.3 ms, 10 of 10 rows |
  | One thread | 2.8 ms, 10 of 10 rows | 4.9 ms, 10 of 10 rows |
  | Everywhere | 10.8 ms, 24 to 40 of 50 rows across runs | 45.2 ms, 50 of 50 rows |

- A failure looks like the scoped rows growing with the number of threads.

## Cleanup

Delete `perf_messages.py`. The database is unchanged.
