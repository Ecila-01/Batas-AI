"""Serialize ingestion and pace embedding writes, with stable IDs for retries."""
import hashlib
import logging
import threading
import time
import uuid

ingestion_lock = threading.Lock()
_last_write = 0.0


def index_chunks(vectorstore, chunks, document_hash, progress=None):
    with ingestion_lock:
        _index_chunks(vectorstore, chunks, document_hash, progress)


def _index_chunks(vectorstore, chunks, document_hash, progress):
    # One chunk per call keeps SDK batching from hiding the actual request rate.
    # Leave room below the observed 100 requests/minute quota for chat queries.
    global _last_write
    for index, chunk in enumerate(chunks):
        identity = f"{document_hash}:{index}:{hashlib.sha256(chunk.page_content.encode()).hexdigest()}"
        point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, identity))
        existing = vectorstore.client.retrieve(
            collection_name=vectorstore.collection_name, ids=[point_id],
            with_payload=False, with_vectors=False,
        )
        if existing:
            if progress:
                progress(index + 1, len(chunks))
            continue
        for attempt in range(6):
            time.sleep(max(0, 1.2 - (time.monotonic() - _last_write)))
            _last_write = time.monotonic()
            try:
                vectorstore.add_documents([chunk], ids=[point_id])
                break
            except Exception as error:
                message = str(error).lower()
                if attempt == 5 or not any(token in message for token in (
                    "429", "resource_exhausted", "rate limit", "503", "timeout", "timed out"
                )):
                    raise
                delay = min(120, 15 * (2 ** attempt))
                logging.warning("Indexing paused for %s seconds before retry %s", delay, attempt + 1)
                time.sleep(delay)
        if progress:
            progress(index + 1, len(chunks))
