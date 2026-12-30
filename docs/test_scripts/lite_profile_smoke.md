# Test: Lite profile runs the whole app as one process

## Purpose

Verifies that `config.settings.lite` serves OpenContracts with no PostgreSQL,
Redis, Celery worker or sidecar container: a document uploaded through the UI
is parsed, embedded and searchable, and the browser is notified.

Automated coverage of the same flow:
`opencontractserver/tests/lite/test_server_smoke.py` and `test_restart.py`. This
script adds the parts a headless test cannot judge (the real UI, the real
embedding model).

## Prerequisites

- Python 3.12 with `pip install -r requirements/lite.txt`
- `python -m nltk.downloader stopwords punkt`
- Frontend built: `cd frontend && yarn install && yarn build`
- Nothing listening on port 8000; **no** PostgreSQL or Redis running
- Network access on first run (the embedding model, ~87 MB, is downloaded once)

## Steps

1. Start from an empty data directory.
   ```bash
   export DJANGO_SETTINGS_MODULE=config.settings.lite
   export OC_LITE_DATA_DIR=/tmp/oc-lite-smoke && rm -rf "$OC_LITE_DATA_DIR"
   export DJANGO_SUPERUSER_USERNAME=admin DJANGO_SUPERUSER_EMAIL=admin@example.com \
          DJANGO_SUPERUSER_PASSWORD=lite-smoke-pass
   python manage.py run_lite
   ```
2. Open <http://127.0.0.1:8000/login> and sign in as `admin`. Before uploading
   anything, open **Corpuses** and click **My Documents**.
3. Create a corpus and upload
   `opencontractserver/tests/fixtures/EtonPharmaceuticalsInc_20191114_10-Q_EX-10.1_11893941_EX-10.1_Development_Agreement_ZrZJLLv.pdf`
   into it.
4. Wait for the "document processed" notification, then open the document from
   the corpus.
5. Search the corpus for `who owns the intellectual property`.
6. Stop the server (Ctrl-C), start it again with the same command, and reload
   the corpus page.
7. Upload three more PDFs and kill the server right away
   (`pkill -9 -f 'manage.py run_lite'`). Start it again.
8. While it runs, start a second one with `python manage.py run_lite --port 8001`.
9. Open <http://127.0.0.1:8000/admin/settings> and
   <http://127.0.0.1:8000/django-admin/>.

## Expected Results

- Step 1: the log shows `Lite database created.`, the embedded worker's
  `celery@... ready.` line and `OpenContracts (lite) listening on ...` within
  about 20 seconds. `$OC_LITE_DATA_DIR` contains `opencontracts.sqlite3`,
  `secret_key` and (after step 3) `media/` and `models/`.
- Step 2: the corpus page opens at `/c/<user>/My-Documents`.
- Step 3-4: the notification arrives without a page reload, about 10 seconds
  after the upload (longer on the first upload, which downloads the model). The
  document shows 23 pages with section headers and paragraphs annotated.
- Step 5: results include the intellectual-property clauses (Article 7).
- Step 6: the log shows `Lite database is up to date.`; the corpus, document,
  annotations and search results are unchanged.
- Step 7: all three documents finish without being uploaded again.
- Step 8: the second server exits and names the data directory that is in use.
- Step 9: the first is the application's own settings page, the second the
  Django admin.
- At no point does the log contain `database is locked`.

## Cleanup

```bash
rm -rf /tmp/oc-lite-smoke
```
