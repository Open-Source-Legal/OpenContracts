"""The lite run profile's building blocks, tested without SQLite.

Channel layer, embedded worker wiring, frontend views, the in-process parser
and embedder, and the seed registry all run on the suite's normal database.
What needs a real SQLite database lives in ``opencontractserver/tests/lite``.
"""

from __future__ import annotations

import asyncio
import re
import sys
import tempfile
import threading
import time
import types
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qsl, unquote, urlsplit

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.files.base import ContentFile
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.operations import RunPython, SeparateDatabaseAndState
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from opencontractserver.constants.embeddings import (
    LOCAL_ONNX_EMBEDDER_MODEL,
    LOCAL_ONNX_EMBEDDER_VECTOR_SIZE,
)
from opencontractserver.constants.lite import LITE_MEDIA_URL_LIFETIME_SECONDS
from opencontractserver.lite import checks as lite_checks
from opencontractserver.lite import media as lite_media
from opencontractserver.lite import views as lite_views
from opencontractserver.lite import worker as lite_worker
from opencontractserver.lite.channel_layer import ThreadSafeInMemoryChannelLayer
from opencontractserver.lite.db.functions import like
from opencontractserver.lite.media import SignedMediaStorage
from opencontractserver.lite.seeds import SEED_MIGRATIONS
from opencontractserver.pipeline.base.exceptions import DocumentParsingError
from opencontractserver.pipeline.embedders import local_onnx_embedder
from opencontractserver.pipeline.embedders.local_onnx_embedder import LocalOnnxEmbedder
from opencontractserver.pipeline.parsers import warp_ingest_parser
from opencontractserver.pipeline.parsers.warp_ingest_local_parser import (
    WarpIngestLocalParser,
)
from opencontractserver.pipeline.registry import get_registry

FIXTURES = Path(__file__).parent / "fixtures"

# The sender thread waits one second, then broadcasts. A woken consumer has the
# message right away; an unwoken one only gets it when the deadline timer
# happens to wake its loop.
_DELIVERY_DEADLINE_SECONDS = 6
_PROMPT_DELIVERY_SECONDS = 3


async def _receive_group_message_sent_from_a_thread(layer) -> float:
    """Join a group, have another thread ``group_send`` to it, return the wait."""
    channel = await layer.new_channel()
    await layer.group_add("notifications", channel)

    def send_from_worker_thread():
        time.sleep(1)
        async_to_sync(layer.group_send)("notifications", {"type": "ping"})

    threading.Thread(target=send_from_worker_thread, daemon=True).start()
    started = time.monotonic()
    message = await asyncio.wait_for(layer.receive(channel), _DELIVERY_DEADLINE_SECONDS)
    assert message == {"type": "ping"}
    return time.monotonic() - started


class ThreadSafeChannelLayerTests(SimpleTestCase):
    def test_cross_thread_group_send_is_delivered(self):
        """The stock InMemoryChannelLayer enqueues such a message without
        waking the consumer, which then only sees it when something else
        happens to wake its event loop."""
        waited = asyncio.run(
            _receive_group_message_sent_from_a_thread(ThreadSafeInMemoryChannelLayer())
        )
        self.assertLess(waited, _PROMPT_DELIVERY_SECONDS)

    def test_same_loop_send_still_works(self):
        async def scenario():
            layer = ThreadSafeInMemoryChannelLayer()
            channel = await layer.new_channel()
            await layer.group_add("g", channel)
            await layer.group_send("g", {"type": "a"})
            await layer.send(channel, {"type": "b"})
            return [await layer.receive(channel), await layer.receive(channel)]

        self.assertEqual(asyncio.run(scenario()), [{"type": "a"}, {"type": "b"}])

    def test_send_before_any_consumer_does_not_hang(self):
        async def scenario():
            layer = ThreadSafeInMemoryChannelLayer()
            await layer.group_send("nobody", {"type": "a"})

        asyncio.run(scenario())

    def test_adopts_a_new_loop_after_the_old_one_closed(self):
        layer = ThreadSafeInMemoryChannelLayer()
        for _ in range(2):  # each asyncio.run() is a fresh loop
            waited = asyncio.run(_receive_group_message_sent_from_a_thread(layer))
            self.assertLess(waited, _PROMPT_DELIVERY_SECONDS)


class EmbeddedWorkerTests(SimpleTestCase):
    def test_worker_consumes_every_routed_queue(self):
        from config.celery_app import app

        queues = lite_worker.routed_queues(app)
        self.assertIn(app.conf.task_default_queue, queues)
        routes: dict = settings.CELERY_TASK_ROUTES
        for route in routes.values():
            self.assertIn(route["queue"], queues)
        schedule: dict = settings.CELERY_BEAT_SCHEDULE
        for entry in schedule.values():
            if "queue" in entry.get("options", {}):
                self.assertIn(entry["options"]["queue"], queues)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_no_worker_when_tasks_run_eagerly(self):
        self.assertIsNone(lite_worker.start_embedded_worker())

    @override_settings(
        CELERY_TASK_ALWAYS_EAGER=False,
        LITE_WORKER_CONCURRENCY=3,
        LITE_WORKER_LOG_LEVEL="WARNING",
    )
    def test_starts_one_thread_pool_worker_and_a_beat_thread(self):
        from config.celery_app import app

        started = threading.Event()
        fake_worker = mock.Mock()
        fake_worker.start.side_effect = lambda: started.wait(5)
        self.addCleanup(setattr, lite_worker, "_worker_thread", None)
        self.addCleanup(setattr, lite_worker, "_stop_worker", None)
        self.addCleanup(started.set)

        with mock.patch.object(
            app, "Worker", return_value=fake_worker
        ) as worker_cls, mock.patch.object(lite_worker, "EmbeddedService") as beat:
            first = lite_worker.start_embedded_worker()
            second = lite_worker.start_embedded_worker()

        assert first is not None
        self.assertIs(first, second)  # idempotent while the thread is alive
        self.assertTrue(first.daemon)
        worker_cls.assert_called_once()
        kwargs = worker_cls.call_args.kwargs
        self.assertEqual(kwargs["pool"], "threads")
        self.assertEqual(kwargs["concurrency"], 3)
        # Beat runs on a thread here. The worker's own beat option would fork
        # a child whose in-memory broker this worker never sees.
        self.assertNotIn("beat", kwargs)
        beat.assert_called_once_with(
            app, thread=True, scheduler_cls=settings.CELERY_BEAT_SCHEDULER
        )
        beat.return_value.start.assert_called_once_with()
        self.assertEqual(kwargs["queues"], lite_worker.routed_queues(app))

        # Queued tasks are dropped first; stopping then waits for running ones.
        lite_worker.stop_embedded_worker()
        lite_worker.stop_embedded_worker()  # nothing left to stop
        self.assertEqual(
            fake_worker.mock_calls[-2:],
            [
                mock.call.pool.executor.shutdown(wait=False, cancel_futures=True),
                mock.call.stop(),
            ],
        )


@override_settings(
    ROOT_URLCONF="opencontractserver.lite.urls",
    LITE_FRONTEND_ALLOW_IMPORTS=True,
    ALLOWED_HOSTS=["testserver"],
)
class LiteFrontendViewTests(TestCase):
    def setUp(self):
        self.build = Path(tempfile.mkdtemp())
        (self.build / "assets").mkdir()
        (self.build / "index.html").write_text("<html>spa shell</html>")
        (self.build / "assets" / "app.js").write_text("console.log('app')")
        # A stale file from the container build must not shadow the live view.
        (self.build / "env-config.js").write_text("window._env_ = {}")

    def _get(self, path):
        with override_settings(LITE_FRONTEND_DIR=self.build):
            return self.client.get(path)

    def test_env_config_points_the_frontend_at_the_serving_origin(self):
        response = self._get("/env-config.js")
        body = response.content.decode()
        self.assertEqual(response["Content-Type"], "application/javascript")
        self.assertEqual(response["Cache-Control"], "no-store")
        # Not the server's idea of its address: a TLS proxy may be in front.
        self.assertIn("REACT_APP_API_ROOT_URL = window.location.origin", body)
        self.assertIn('"REACT_APP_USE_AUTH0": false', body)
        self.assertIn('"REACT_APP_ALLOW_IMPORTS": true', body)

    def test_env_config_tells_the_frontend_what_a_local_install_sends(self):
        """The first-start dialog shows this instead of the hosted demo's terms."""
        for enabled, sent in ((True, "true"), (False, "false")):
            with self.subTest(TELEMETRY_ENABLED=enabled):
                with override_settings(TELEMETRY_ENABLED=enabled):
                    body = self._get("/env-config.js").content.decode()
                self.assertIn('"REACT_APP_LOCAL_INSTALL": true', body)
                self.assertIn(f'"REACT_APP_USAGE_STATISTICS": {sent}', body)

    def test_env_config_tells_the_frontend_whether_to_fetch_map_tiles(self):
        for enabled, fetched in ((True, "true"), (False, "false")):
            with self.subTest(LITE_MAP_TILES=enabled):
                with override_settings(LITE_MAP_TILES=enabled):
                    body = self._get("/env-config.js").content.decode()
                self.assertIn(f'"REACT_APP_MAP_TILES": {fetched}', body)

    def test_root_and_client_side_routes_get_the_spa_shell(self):
        for path in ("/", "/corpuses", "/c/some-user/some-corpus"):
            response = self._get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertEqual(
                b"".join(response.streaming_content), b"<html>spa shell</html>"
            )
            self.assertEqual(response["Cache-Control"], "no-cache")

    def test_build_assets_are_served_as_files(self):
        response = self._get("/assets/app.js")
        self.assertEqual(b"".join(response.streaming_content), b"console.log('app')")

    def test_path_traversal_is_rejected(self):
        self.assertEqual(self._get("/../../etc/passwd").status_code, 400)

    def test_api_routes_are_not_swallowed_by_the_frontend(self):
        self.assertJSONEqual(self._get("/api/health/").content, {"status": "ok"})
        self.assertIn(b"User-agent", self._get("/robots.txt").content)

    def test_missing_build_explains_itself(self):
        with override_settings(LITE_FRONTEND_DIR=self.build / "nope"):
            response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"no frontend build was found", response.content)

    def test_frontend_is_read_only(self):
        self.assertEqual(self.client.post("/corpuses").status_code, 405)
        with override_settings(LITE_FRONTEND_DIR=self.build):
            self.assertEqual(self.client.head("/corpuses").status_code, 200)

    def test_unhashed_build_files_are_revalidated(self):
        self.assertEqual(self._get("/assets/app.js")["Cache-Control"], "no-cache")

    def test_a_missing_trailing_slash_is_added(self):
        """The catch-all hides that from CommonMiddleware."""
        response = self._get("/api/health?probe=1")
        self.assertRedirects(
            response, "/api/health/?probe=1", fetch_redirect_response=False
        )

    def test_adding_the_slash_never_leaves_the_site(self):
        """A browser reads "//host/" as another site. No API route starts with a
        slash today, so have one match."""
        request = RequestFactory().get("/")
        request.path = "//elsewhere.example/api"
        with (
            override_settings(LITE_FRONTEND_DIR=self.build),
            mock.patch.object(lite_views, "is_valid_path", return_value=True),
        ):
            response = lite_views.frontend(request, "/elsewhere.example/api")
        self.assertEqual(response["Location"], "/%2Felsewhere.example/api/")

    def test_unknown_api_and_asset_paths_are_not_found(self):
        """The frontend's page with status 200 would hide the mistake."""
        for path in ("/api/nope/", "/static/nope.css", "/assets/old-build.js"):
            self.assertEqual(self._get(path).status_code, 404, path)

    def test_bare_admin_opens_the_django_admin(self):
        self.assertRedirects(
            self._get("/admin"), reverse("admin:index"), fetch_redirect_response=False
        )


class SignedMediaTests(SimpleTestCase):
    """Uploads are private: a file is served to whoever was handed its URL."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.storage = SignedMediaStorage(location=tmp.name, base_url="/media/")
        self.name = self.storage.save("docs/Lease & co é.pdf", ContentFile(b"%PDF"))
        overrides = override_settings(MEDIA_ROOT=tmp.name)
        overrides.enable()
        self.addCleanup(overrides.disable)

    def _open(self, url: str):
        parts = urlsplit(url)
        path = unquote(parts.path).removeprefix("/media/")
        request = RequestFactory().get("/media/", dict(parse_qsl(parts.query)))
        return lite_views.media(request, path)

    def test_the_url_from_the_storage_opens_the_file(self):
        response = self._open(self.storage.url(self.name))
        self.assertEqual(b"".join(response.streaming_content), b"%PDF")
        # An uploaded page must not run on the application's origin.
        self.assertEqual(response["Content-Disposition"], "attachment")
        self.assertEqual(response["Cache-Control"], "private")

    def test_a_guessed_or_altered_url_is_refused(self):
        self.storage.save("docs/other.pdf", ContentFile(b"secret"))
        url = self.storage.url(self.name)
        later = str(int(dict(parse_qsl(urlsplit(url).query))["expires"]) + 1)
        for altered in (
            f"/media/{self.name}",
            f"/media/docs/other.pdf?{urlsplit(url).query}",
            re.sub(r"expires=\d+", f"expires={later}", url),
            re.sub(r"expires=\d+", f"expires={'9' * 5000}", url),
            re.sub(r"expires=\d+", "expires=never", url),
        ):
            self.assertEqual(self._open(altered).status_code, 403, altered[:80])

    def test_a_url_expires_but_never_right_after_it_was_made(self):
        url = self.storage.url(self.name)
        now = time.time()
        for wait, status in (
            (LITE_MEDIA_URL_LIFETIME_SECONDS - 1, 200),
            (2 * LITE_MEDIA_URL_LIFETIME_SECONDS + 1, 403),
        ):
            with mock.patch.object(lite_media.time, "time", return_value=now + wait):
                self.assertEqual(self._open(url).status_code, status)

    def test_the_url_is_stable_so_browsers_can_cache_the_file(self):
        with mock.patch.object(lite_media.time, "time") as clock:
            clock.return_value = float(LITE_MEDIA_URL_LIFETIME_SECONDS)
            first = self.storage.url(self.name)
            clock.return_value += 60
            self.assertEqual(self.storage.url(self.name), first)


class LikeFunctionTests(SimpleTestCase):
    def test_matches_like_sql_but_folds_case_in_every_script(self):
        for pattern, value, expected in (
            ("%économie%", "La Économie du droit", True),
            ("%ДОГОВОР%", "настоящий договор", True),
            ("%lease%", "Master LEASE\nAgreement", True),
            ("a_c", "abc", True),
            ("a_c", "ac", False),
            (r"100\%", "100%", True),
            (r"100\%", "1000", False),
            ("%.*%", "plain", False),
            ("5", 5, True),
            ("%x%", None, None),
        ):
            with self.subTest(pattern=pattern, value=value):
                self.assertEqual(like(pattern, value, "\\"), expected)


class SqliteVersionCheckTests(SimpleTestCase):
    def _errors(self, version, enforce=True):
        with mock.patch.object(
            lite_checks.sqlite3, "sqlite_version_info", version
        ), override_settings(WALLS_ENFORCE_WALLS=enforce):
            return lite_checks.check_sqlite_can_enforce_walls(None)

    def test_ethical_walls_need_a_recent_sqlite(self):
        (error,) = self._errors((3, 45, 1))
        self.assertEqual(error.id, "opencontracts_lite.E001")
        self.assertEqual(self._errors((3, 46, 0)), [])
        self.assertEqual(self._errors((3, 40, 1), enforce=False), [])


def _export(**overrides):
    return {
        "content": "text",
        "pawls_file_content": [],
        "labelled_text": [{}],
        "relationships": [],
        "page_count": 1,
        **overrides,
    }


def _fake_warp_ingest(result):
    """A stand-in ``warp_ingest.ingestor.pdf_ingestor`` recording its calls."""
    calls: list = []

    class PDFIngestor:
        def __init__(self, path, parse_options):
            calls.append((path, Path(path).read_bytes(), parse_options))
            if isinstance(result, Exception):
                raise result
            self.return_dict = {"result": result}

    module = types.ModuleType("warp_ingest.ingestor.pdf_ingestor")
    setattr(module, "PDFIngestor", PDFIngestor)
    return module, calls


class WarpIngestLocalParserTests(TestCase):
    def _parse(self, result, **kwargs):
        module, calls = _fake_warp_ingest(result)
        with mock.patch.dict(
            sys.modules, {"warp_ingest.ingestor.pdf_ingestor": module}
        ):
            try:
                return WarpIngestLocalParser().parse_pdf_bytes(b"%PDF", **kwargs), calls
            finally:
                self.calls = calls

    def test_is_registered_as_a_pdf_parser(self):
        paths = {d.class_name for d in get_registry().parsers}
        self.assertIn(
            "opencontractserver.pipeline.parsers.warp_ingest_local_parser."
            "WarpIngestLocalParser",
            paths,
        )

    def test_returns_the_export_and_cleans_up_its_temp_file(self):
        export, calls = self._parse(_export(), doc_id=7, semantic_units=True)
        self.assertEqual(export, _export())
        ((path, written, options),) = calls
        self.assertEqual(written, b"%PDF")
        self.assertFalse(Path(path).exists())
        self.assertEqual(options["render_format"], "opencontracts")
        self.assertTrue(options["semantic_units"])
        self.assertFalse(options["apply_ocr"])

    def test_conflicting_ocr_flags_fail_permanently(self):
        with self.assertRaises(DocumentParsingError) as caught:
            self._parse(_export(), apply_ocr=True, disable_ocr=True)
        self.assertFalse(caught.exception.is_transient)
        self.assertEqual(self.calls, [])

    def test_parser_failure_is_permanent_and_cleans_up(self):
        with self.assertRaises(DocumentParsingError) as caught:
            self._parse(ValueError("bad xref"), doc_id=3)
        self.assertFalse(caught.exception.is_transient)
        self.assertIn("bad xref", str(caught.exception))
        self.assertFalse(Path(self.calls[0][0]).exists())

    def test_non_export_result_is_rejected(self):
        with self.assertRaises(DocumentParsingError):
            self._parse({"page_dim": [1, 1]})

    def test_missing_dependency_names_the_requirements_file(self):
        with mock.patch.dict(sys.modules, {"warp_ingest.ingestor.pdf_ingestor": None}):
            with self.assertRaises(DocumentParsingError) as caught:
                WarpIngestLocalParser().parse_pdf_bytes(b"%PDF")
        self.assertIn("requirements/lite.txt", str(caught.exception))
        self.assertFalse(caught.exception.is_transient)

    def test_document_parse_reads_storage_through_the_size_guard(self):
        module, calls = _fake_warp_ingest(_export())
        with mock.patch.dict(
            sys.modules, {"warp_ingest.ingestor.pdf_ingestor": module}
        ), mock.patch(
            "opencontractserver.pipeline.parsers.warp_ingest_local_parser."
            "read_pdf_within_limit",
            return_value=(b"%PDF-stored", "Title"),
        ) as read:
            export = WarpIngestLocalParser()._parse_document_impl(user_id=1, doc_id=42)
        self.assertEqual(export, _export())
        read.assert_called_once_with(42, 200)
        self.assertEqual(calls[0][1], b"%PDF-stored")

    def test_oversized_pdf_is_refused_before_it_is_read(self):
        document = mock.Mock(title="Big")
        document.pdf_file.name = "big.pdf"
        megabyte = 1024 * 1024
        with mock.patch(
            "opencontractserver.documents.models.Document.objects.get",
            return_value=document,
        ), mock.patch.object(warp_ingest_parser, "default_storage") as storage:
            storage.size.return_value = 3 * megabyte
            with self.assertRaises(DocumentParsingError) as caught:
                warp_ingest_parser.read_pdf_within_limit(1, max_file_size_mb=2)
            storage.open.assert_not_called()
        self.assertFalse(caught.exception.is_transient)

    def test_parses_a_real_pdf_in_process(self):
        try:
            import warp_ingest.ingestor.pdf_ingestor  # noqa: F401
        except Exception as exc:  # not installed, or NLTK data missing
            self.skipTest(f"warp-ingest unavailable: {exc}")
        export = WarpIngestLocalParser().parse_pdf_bytes(
            (FIXTURES / "sample.pdf").read_bytes(), doc_id=1
        )
        self.assertGreater(export["page_count"], 0)
        self.assertEqual(len(export["pawls_file_content"]), export["page_count"])
        self.assertTrue(export["content"].strip())
        self.assertTrue(export["labelled_text"])
        self.assertTrue(all(a["structural"] for a in export["labelled_text"]))


class LocalOnnxEmbedderTests(TestCase):
    def setUp(self):
        local_onnx_embedder._models.clear()
        self.addCleanup(local_onnx_embedder._models.clear)
        self.loaded: list = []
        loaded = self.loaded

        class TextEmbedding:
            def __init__(self, model_name, cache_dir=None, local_files_only=False):
                loaded.append((model_name, cache_dir, local_files_only))

            def embed(self, texts):
                import numpy as np

                for text in texts:
                    if text == "boom":
                        raise RuntimeError("inference failed")
                    yield np.full(LOCAL_ONNX_EMBEDDER_VECTOR_SIZE, len(text), "float32")

        fastembed = types.ModuleType("fastembed")
        setattr(fastembed, "TextEmbedding", TextEmbedding)
        patcher = mock.patch.dict(sys.modules, {"fastembed": fastembed})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_is_registered_with_an_indexed_dimension(self):
        self.assertEqual(LocalOnnxEmbedder.vector_size, 384)
        paths = {d.class_name for d in get_registry().embedders}
        self.assertIn(
            "opencontractserver.pipeline.embedders.local_onnx_embedder."
            "LocalOnnxEmbedder",
            paths,
        )

    @override_settings(LOCAL_EMBEDDER_CACHE_DIR="/models")
    def test_batch_returns_plain_float_lists(self):
        vectors: Any = LocalOnnxEmbedder().embed_texts_batch(["ab", "abcd"])
        self.assertEqual([v[0] for v in vectors], [2.0, 4.0])
        self.assertEqual(len(vectors[0]), LOCAL_ONNX_EMBEDDER_VECTOR_SIZE)
        self.assertIsInstance(vectors[0], list)
        self.assertEqual(self.loaded, [(LOCAL_ONNX_EMBEDDER_MODEL, "/models", False)])

    @override_settings(
        LOCAL_EMBEDDER_CACHE_DIR="/models", LOCAL_EMBEDDER_BUNDLED_DIR="/app/models"
    )
    def test_only_the_bundled_model_is_kept_offline(self):
        """Another model must be downloaded, and not into the installed app."""
        LocalOnnxEmbedder().embed_texts_batch(["a"])
        LocalOnnxEmbedder().embed_texts_batch(["a"], model_name="another/model")
        self.assertEqual(
            self.loaded,
            [
                (LOCAL_ONNX_EMBEDDER_MODEL, "/app/models", True),
                ("another/model", "/models", False),
            ],
        )

    def test_single_text_goes_through_the_batch_path(self):
        vector: Any = LocalOnnxEmbedder().embed_text("abc")
        self.assertEqual(vector[0], 3.0)

    def test_model_is_loaded_once_per_process(self):
        LocalOnnxEmbedder().embed_text("a")
        LocalOnnxEmbedder().embed_texts_batch(["b"])
        self.assertEqual(len(self.loaded), 1)

    def test_empty_batch_loads_nothing(self):
        self.assertEqual(LocalOnnxEmbedder().embed_texts_batch([]), [])
        self.assertEqual(self.loaded, [])

    def test_inference_failure_fails_the_whole_batch(self):
        self.assertIsNone(LocalOnnxEmbedder().embed_texts_batch(["ok", "boom"]))


# Data migrations a fresh lite database does not need: backfills of rows that
# cannot exist yet, and seeds superseded by a later migration that is run
# (agents.0002/0003 predate the agent slug column; agents.0004 re-creates the
# same default agents with slugs). A fresh lite database is built from the
# models and seeded by ``opencontractserver/lite/seeds.py``, so every data
# migration has to be either in ``SEED_MIGRATIONS`` there or listed here.
NON_SEEDING_DATA_MIGRATIONS = frozenset("""
    agents.0002_create_default_agents
    agents.0003_add_slug_field
    analyzer.0021_hash_analysis_callback_token
    analyzer.0024_publish_builtin_enrichment_analyzers
    annotations.0039_add_annotation_privacy_fields
    annotations.0053_backfill_content_modalities
    annotations.0055_isolate_structural_sets
    annotations.0059_add_embedding_unique_constraints
    annotations.0066_remove_annotation_tokens_jsons_bounding_box
    annotations.0068_enforce_embedder_path_not_null
    annotations.0071_grounding_annotation_unique_constraints
    annotations.0079_corpusreference_uniq_corpusref_source_type_nullkey
    annotations.0082_seed_authority_namespaces
    annotations.0083_backfill_corpusreference_classification
    annotations.0085_reseed_authority_namespaces
    annotations.0086_reseed_authority_namespaces_v2
    annotations.0090_reseed_authority_namespaces_v2
    annotations.0093_load_authority_namespaces_baseline
    annotations.0106_annotation_version_decision
    annotations.0107_grounding_annotation_source_extract
    annotations.0108_evidence_unique_per_extract
    annotations.0110_parser_output_has_no_corpus
    annotations.0112_link_label_sets_made_for_a_corpus
    research.0006_researchreport_source_records
    research.0007_hide_saved_run_chats
    sites.0003_set_site_domain_and_name
    conversations.0022_count_votes_on_threads
    corpuses.0027_grant_permission_to_corpus_creators
    corpuses.0028_fix_grant_permission_to_corpus_creators
    corpuses.0039_remove_corpus_documents_m2m
    corpuses.0040_corpus_created_with_embedder
    corpuses.0043_backfill_corpus_slugs
    corpuses.0050_corpus_description_preview
    corpuses.0052_corpus_preferred_llm
    corpuses.0054_canonical_caml_backfill
    corpuses.0061_unfile_memory_documents
    corpuses.0064_finish_guardian_upgrade
    corpuses.0065_move_articles_to_their_path
    corpuses.0066_recount_engagement
    documents.0024_initialize_dual_tree_versioning
    documents.0030_document_processing_error_and_more
    documents.0031_add_pipeline_settings
    documents.0035_add_enabled_components_to_pipeline_settings
    documents.0037_add_default_reranker_to_pipeline_settings
    documents.0039_add_preferred_enrichers_to_pipeline_settings
    documents.0040_add_default_llm_to_pipeline_settings
    documents.0043_add_file_converter_support
    documents.0045_worker_copy_processing_status
    documents.0047_one_corpus_per_document
    extracts.0032_metadata_out_of_extract_cells
    notifications.0007_notification_analysis_idempotency_constraint
    notifications.0009_drop_moderator_username
    users.0002_setup_permissions_group
    users.0009_setup_extract_permissions
    users.0010_setup_query_permissions
    users.0011_setup_document_row_analysis_permissions
    users.0013_auto_20250124_0752
    users.0014_auto_20250224_0600
    users.0028_backfill_user_handles
    users.0029_backfill_oauth_slugs
    worker_uploads.0002_setup_beat_schedule
    worker_uploads.0003_hash_token_keys
    worker_uploads.0007_idempotency_and_recovery
    """.split())


def _has_run_python(operations) -> bool:
    return any(
        isinstance(operation, RunPython)
        or (
            isinstance(operation, SeparateDatabaseAndState)
            and _has_run_python(operation.database_operations)
        )
        for operation in operations
    )


class LiteSeedRegistryTests(SimpleTestCase):
    def test_every_data_migration_is_classified(self):
        disk_migrations = MigrationLoader(None).disk_migrations
        data_migrations = {
            f"{app_label}.{name}"
            for (app_label, name), migration in disk_migrations.items()
            if migration.__module__.startswith("opencontractserver.")
            and _has_run_python(migration.operations)
        }
        unclassified = data_migrations - SEED_MIGRATIONS - NON_SEEDING_DATA_MIGRATIONS
        self.assertFalse(
            unclassified,
            "New data migration(s). If one creates rows on an EMPTY database "
            "(or once a superuser exists), add it to "
            "opencontractserver/lite/seeds.py::SEED_MIGRATIONS so a lite "
            "(SQLite) install gets the same rows; otherwise add it to "
            f"NON_SEEDING_DATA_MIGRATIONS in this file: {sorted(unclassified)}",
        )
        self.assertFalse(
            (SEED_MIGRATIONS | NON_SEEDING_DATA_MIGRATIONS) - data_migrations,
            "Stale entries: these are no longer data migrations.",
        )
        self.assertFalse(SEED_MIGRATIONS & NON_SEEDING_DATA_MIGRATIONS)


class WarpIngestPinTests(SimpleTestCase):
    def test_in_process_parser_and_sidecar_image_are_the_same_release(self):
        root = Path(settings.ROOT_DIR)
        library = re.search(
            r"^warp-ingest==(\S+)", (root / "requirements/lite.txt").read_text(), re.M
        )
        image = re.search(
            r"open-source-legal/warp-ingest:(\S+)",
            (root / "compose/compose.images.yml").read_text(),
        )
        assert library is not None, "requirements/lite.txt must pin warp-ingest"
        assert image is not None
        self.assertEqual(library.group(1), image.group(1))
