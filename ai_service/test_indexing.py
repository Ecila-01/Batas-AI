import ast
from pathlib import Path
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import Mock, patch

import indexing


class IndexingTests(unittest.TestCase):
    def setUp(self):
        self.store = Mock(collection_name="Batas")
        self.store.client.retrieve.return_value = []
        self.chunks = [SimpleNamespace(page_content="Ordinance text")]
        self.clock = patch.object(indexing.time, "sleep").start()
        self.addCleanup(patch.stopall)

    def test_rate_limit_retry_reuses_point_id(self):
        self.store.add_documents.side_effect = [RuntimeError("429 RESOURCE_EXHAUSTED"), None]
        progress = Mock()
        indexing.index_chunks(self.store, self.chunks, "document-hash", progress)
        calls = self.store.add_documents.call_args_list
        self.assertEqual(calls[0].kwargs["ids"], calls[1].kwargs["ids"])
        progress.assert_called_once_with(1, 1)
        self.assertIn(unittest.mock.call(15), self.clock.call_args_list)

    def test_completed_chunks_are_not_embedded_again(self):
        self.store.client.retrieve.return_value = [object()]
        progress = Mock()
        indexing.index_chunks(self.store, self.chunks, "document-hash", progress)
        self.store.add_documents.assert_not_called()
        progress.assert_called_once_with(1, 1)

    def test_persistent_rate_limit_fails_after_bounded_retries(self):
        self.store.add_documents.side_effect = RuntimeError("429")
        progress = Mock()
        with self.assertRaises(RuntimeError):
            indexing.index_chunks(self.store, self.chunks, "document-hash", progress)
        self.assertEqual(self.store.add_documents.call_count, 6)
        progress.assert_not_called()

    def test_nonretryable_failure_is_immediate(self):
        self.store.add_documents.side_effect = RuntimeError("Invalid API key")
        with self.assertRaises(RuntimeError):
            indexing.index_chunks(self.store, self.chunks, "document-hash")
        self.assertEqual(self.store.add_documents.call_count, 1)

    def test_resume_after_partial_write_skips_finished_chunk(self):
        saved = set()
        self.store.client.retrieve.side_effect = lambda **kw: list(saved.intersection(kw["ids"]))

        def save(docs, ids):
            if docs[0].page_content == "second" and not saved:
                self.fail("First chunk must be written first")
            saved.update(ids)

        self.store.add_documents.side_effect = save
        chunks = self.chunks + [SimpleNamespace(page_content="second")]
        indexing.index_chunks(self.store, chunks, "document-hash")
        indexing.index_chunks(self.store, chunks, "document-hash")
        self.assertEqual(self.store.add_documents.call_count, 2)


class JobStatusTests(unittest.TestCase):
    def setUp(self):
        # Exercise the actual job wrapper without importing API clients or credentials.
        tree = ast.parse(Path(__file__).with_name("main.py").read_text(encoding="utf-8"))
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run_ingest_job")
        self.ingest = Mock(return_value=2)
        self.jobs = {"job": {"status": "queued"}}
        self.namespace = {
            "jobs_lock": threading.Lock(), "worker_lock": threading.Lock(),
            "ingest_jobs": self.jobs, "add_single_document": self.ingest,
            "logging": Mock(),
        }
        exec(compile(ast.Module(body=[function], type_ignores=[]), "main.py", "exec"), self.namespace)
        self.request = SimpleNamespace(url="url", local_filename="saved.pdf", source_name="Original.pdf")

    def test_completion_requires_ingestion_success(self):
        self.namespace["run_ingest_job"]("job", self.request)
        self.assertEqual(self.jobs["job"]["status"], "completed")
        self.assertEqual(self.jobs["job"]["completed_chunks"], 2)

    def test_failure_does_not_report_success_or_expose_provider_error(self):
        self.ingest.side_effect = RuntimeError("private provider details")
        self.namespace["run_ingest_job"]("job", self.request)
        self.assertEqual(self.jobs["job"]["status"], "failed")
        self.assertNotIn("private provider details", self.jobs["job"]["error"])


if __name__ == "__main__":
    unittest.main()
