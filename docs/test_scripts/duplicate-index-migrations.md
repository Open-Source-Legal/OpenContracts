# Test: Dropping duplicate indexes, forwards and backwards

## Purpose
The `*_drop_duplicate_indexes` migrations remove only exact copies, and can be
reversed.

## Prerequisites
- A migrated database from before these migrations.
- `psql` access to it (`$DATABASE_URL`).

## Steps
1. Save the current definitions:
   ```bash
   psql "$DATABASE_URL" -Atc "SELECT indexdef FROM pg_indexes WHERE schemaname='public' ORDER BY 1" > before.txt
   ```
2. Apply the migrations, then save the definitions again as `after.txt`:
   ```bash
   docker compose -f local.yml run --rm django python manage.py migrate
   ```
3. Compare the definitions without their names:
   ```bash
   strip() { sed -E 's/CREATE (UNIQUE )?INDEX ("[^"]+"|[^ ]+)/INDEX/' "$1" | sort -u; }
   diff <(strip before.txt) <(strip after.txt)
   ```
4. Reverse them and save the definitions as `reversed.txt`:
   ```bash
   for target in agents:0020 annotations:0108 conversations:0018 corpuses:0062 \
     documents:0047 extracts:0030 notifications:0007 worker_uploads:0008; do
     docker compose -f local.yml run --rm django python manage.py migrate ${target%%:*} ${target##*:}
   done
   ```

## Expected Results
- `before.txt` has 77 more lines than `after.txt`.
- Step 3 prints nothing: every column list that had an index still has one.
- `reversed.txt` equals `before.txt`.

## Cleanup
Run `python manage.py migrate` again.
