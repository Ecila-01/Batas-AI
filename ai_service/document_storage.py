"""Resolve files from the shared document volume without allowing path traversal."""
import os
from pathlib import Path
from urllib.parse import quote


def document_path(filename):
    root = Path(os.getenv('DOCUMENTS_DIR', './documents')).resolve()
    if not filename or Path(filename).name != filename or '/' in filename or '\\' in filename:
        raise ValueError('Invalid document filename')
    target = (root / filename).resolve()
    if not target.is_relative_to(root) or target.suffix.lower() != '.pdf' or not target.is_file():
        raise ValueError('Document is not available in local storage')
    with target.open('rb') as stream:
        if b'%PDF-' not in stream.read(1024):
            raise ValueError('Document is not a PDF')
    return target


def document_url(filename):
    base = os.getenv('PUBLIC_API_URL', 'http://localhost:5000').rstrip('/')
    return f'{base}/api/documents/{quote(filename, safe="")}'
