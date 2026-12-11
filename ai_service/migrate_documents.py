"""Copy Cloudinary PDFs and relink Qdrant payloads without changing vectors.

Run --download before deploying local uploads, then --relink after checking the
public document URLs. The manifest also preserves the original point metadata.
Cloudinary files are never removed by this command.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.parse import unquote, urlparse

import cloudinary
import cloudinary.api
import requests
from qdrant_client import QdrantClient

from document_storage import document_path, document_url


def points(client):
    offset = None
    result = []
    while True:
        batch, offset = client.scroll('Batas', limit=100, offset=offset,
                                      with_payload=True, with_vectors=False)
        result.extend(batch)
        if offset is None:
            return result


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def save_manifest(path, value):
    temporary = path.with_suffix('.json.part')
    temporary.write_text(json.dumps(value, indent=2), encoding='utf8')
    temporary.replace(path)


def download(client, root, manifest_path):
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        for item in manifest['files']:
            assert digest(document_path(item['filename'])) == item['sha256'], 'PDF checksum changed'
        print(f"Existing manifest verified: {len(manifest['files'])} URL mappings.")
        return

    cloud_name = os.environ['CLOUDINARY_CLOUD_NAME']
    cloudinary.config(cloud_name=cloud_name,
                      api_key=os.environ['CLOUDINARY_API_KEY'],
                      api_secret=os.environ['CLOUDINARY_API_SECRET'], secure=True)
    urls = set()
    cursor = None
    while True:
        options = dict(type='upload', resource_type='raw', prefix='Batas/', max_results=500)
        if cursor:
            options['next_cursor'] = cursor
        response = cloudinary.api.resources(**options)
        for resource in response.get('resources', []):
            url = resource['secure_url']
            if urlparse(url).path.lower().endswith('.pdf'):
                urls.add(url)
        cursor = response.get('next_cursor')
        if not cursor:
            break

    saved_points = []
    for point in points(client):
        metadata = (point.payload or {}).get('metadata', {})
        url = metadata.get('url', '')
        if url:
            parsed = urlparse(url)
            if parsed.hostname == 'res.cloudinary.com':
                urls.add(url)
            elif not url.startswith(document_url('')):
                raise ValueError('A citation uses an unexpected document host; inspect before migrating.')
        saved_points.append({'id': str(point.id) if not isinstance(point.id, int) else point.id,
                             'metadata': metadata})

    manifest = {'files': [], 'points': saved_points}
    for url in sorted(urls):
        parsed = urlparse(url)
        if (parsed.scheme != 'https' or parsed.hostname != 'res.cloudinary.com'
                or parsed.path.split('/')[1] != cloud_name):
            raise ValueError('Unexpected Cloudinary URL')
        basename = re.sub(r'[^a-zA-Z0-9_.-]', '_', unquote(parsed.path.rsplit('/', 1)[-1]))
        if not basename.lower().endswith('.pdf'):
            raise ValueError('A source URL does not identify a PDF')
        filename = hashlib.sha256(url.encode()).hexdigest()[:16] + '-' + basename[-150:]
        destination = root / filename
        temporary = destination.with_suffix('.pdf.part')
        if destination.exists():
            document_path(filename)
        else:
            try:
                with requests.get(url, stream=True, timeout=(15, 120)) as response:
                    response.raise_for_status()
                    total = 0
                    with temporary.open('wb') as stream:
                        for chunk in response.iter_content(1024 * 1024):
                            total += len(chunk)
                            if total > 100 * 1024 * 1024:
                                raise ValueError('Migration PDF exceeds 100 MiB')
                            stream.write(chunk)
                with temporary.open('rb') as stream:
                    if b'%PDF-' not in stream.read(1024):
                        raise ValueError('Downloaded file is not a PDF')
                temporary.replace(destination)
            finally:
                temporary.unlink(missing_ok=True)
        manifest['files'].append({'old_url': url, 'filename': filename,
                                  'sha256': digest(destination)})
        print(f"Saved {filename}: {destination.stat().st_size:,} bytes")

    if not manifest['files']:
        raise ValueError('No PDFs found; stopping migration')
    save_manifest(manifest_path, manifest)
    print(f"Downloaded {len(manifest['files'])} PDFs. Original point metadata saved in the manifest.")


def relink(client, manifest_path):
    manifest = json.loads(manifest_path.read_text())
    mapping = {}
    for item in manifest['files']:
        assert digest(document_path(item['filename'])) == item['sha256'], 'PDF checksum changed'
        url = document_url(item['filename'])
        with requests.get(url, stream=True, timeout=(15, 30)) as response:
            response.raise_for_status()
            header = next(response.iter_content(1024), b'')
            if b'%PDF-' not in header:
                raise ValueError('Public PDF endpoint did not return a PDF')
        mapping[item['old_url']] = url

    collection_points = points(client)
    allowed = set(mapping) | set(mapping.values())
    for point in collection_points:
        url = (point.payload or {}).get('metadata', {}).get('url', '')
        if url and url not in allowed:
            raise ValueError('A citation is missing from the migration manifest')

    updated = 0
    for point in collection_points:
        metadata = dict((point.payload or {}).get('metadata', {}))
        old_url = metadata.get('url', '')
        if old_url in mapping:
            metadata['url'] = mapping[old_url]
            client.set_payload('Batas', payload={'metadata': metadata}, points=[point.id], wait=True)
            updated += 1
    print(f"Updated citation links on {updated} points. Collection count: {client.count('Batas', exact=True).count}.")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--download', action='store_true')
    action.add_argument('--relink', action='store_true')
    args = parser.parse_args()
    root = Path(os.environ['DOCUMENTS_DIR']).resolve()
    if not root.is_dir():
        raise SystemExit('Document storage is not mounted')
    client = QdrantClient(url=os.environ['QDRANT_URL'], api_key=os.environ['QDRANT_API_KEY'], timeout=60)
    manifest = root / '.migration-manifest.json'
    if args.download:
        download(client, root, manifest)
    else:
        relink(client, manifest)
