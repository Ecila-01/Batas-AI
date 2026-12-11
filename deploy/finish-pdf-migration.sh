#!/usr/bin/env bash
# Apply the prepared patch and migrate documents without deleting cloud assets.
set -euo pipefail
umask 077

if [ "$(id -u)" -ne 0 ]; then
    echo 'Run this script with sudo.'
    exit 1
fi
patch=${1:?Pass the absolute path to batas-local-pdfs.patch}
test -f "$patch"
project=$(docker inspect --format \
    '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' \
    batas-ai-ai-service-1)
test -n "$project"
cd "$project"
mountpoint -q /srv/batas-storage/pdfs
mountpoint -q /srv/batas-storage/qdrant
systemctl is-active --quiet batas-qdrant
test -d /srv/batas-storage/pdfs/data
git -c safe.directory="$project" apply --check "$patch"

backup="/root/batas-pdfs-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -m 700 "$backup"
tar -czf "$backup/before-migration.tar.gz" \
    server/server.js ai_service/main.py ai_service/bulk_ingest.py \
    docker-compose.yml ai_service/.env server/.env
cp -a /etc/fstab "$backup/fstab"
git -c safe.directory="$project" apply "$patch"
docker compose config --quiet

# Compilation and dependency checks happen before replacing running containers.
docker compose build ai-service server
docker compose run --rm --no-deps -T --entrypoint python ai-service \
    -m py_compile main.py bulk_ingest.py document_storage.py migrate_documents.py
docker compose run --rm --no-deps -T --entrypoint node server --check server.js
docker compose run --rm --no-deps -T --entrypoint node server --check document-storage.js

# Only this one-off migration container gets write access to the PDF volume.
docker compose run --rm --no-deps -T \
    --volume /srv/batas-storage/pdfs/data:/app/documents:rw \
    --entrypoint python ai-service migrate_documents.py --download
cp /srv/batas-storage/pdfs/data/.migration-manifest.json "$backup/manifest.json"

# Order the PDF mount before Docker on subsequent boots, without restarting Docker.
python3 - <<'PY'
from pathlib import Path
path = Path('/etc/fstab')
lines = path.read_text().splitlines()
matched = False
for index, line in enumerate(lines):
    fields = line.split()
    if len(fields) >= 4 and fields[1] == '/srv/batas-storage/pdfs':
        options = fields[3].split(',')
        if 'x-systemd.before=docker.service' not in options:
            options.append('x-systemd.before=docker.service')
        fields[3] = ','.join(options)
        lines[index] = '\t'.join(fields)
        matched = True
assert matched, 'PDF mount entry missing from fstab'
path.write_text('\n'.join(lines) + '\n')
PY
systemctl daemon-reload

docker compose up -d --no-deps --force-recreate ai-service
docker compose exec -T ai-service python - <<'PY'
import time
import urllib.request
for attempt in range(45):
    try:
        with urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3) as response:
            assert response.status == 200
        break
    except Exception:
        if attempt == 44:
            raise
        time.sleep(1)
print('AI service health: passed')
PY
docker compose up -d --no-deps --force-recreate server

docker compose exec -T server node - <<'JS'
const fs = require('node:fs');
const { createHash } = require('node:crypto');
const path = require('node:path');
(async () => {
    for (let attempt = 0; ; attempt++) {
        try {
            const response = await fetch('http://127.0.0.1:5000/api/ping');
            if (!response.ok) throw Error('API is not ready');
            break;
        } catch (error) {
            if (attempt >= 44) throw error;
            await new Promise(resolve => setTimeout(resolve, 1000));
        }
    }
    const manifest = JSON.parse(fs.readFileSync('/app/documents/.migration-manifest.json', 'utf8'));
    for (const file of manifest.files) {
        const url = process.env.PUBLIC_API_URL.replace(/\/$/, '') + '/api/documents/' + encodeURIComponent(file.filename);
        const response = await fetch(url, { signal: AbortSignal.timeout(30000) });
        if (!response.ok) throw Error('Public PDF download failed');
        const bytes = Buffer.from(await response.arrayBuffer());
        if (createHash('sha256').update(bytes).digest('hex') !== file.sha256) throw Error('Public PDF checksum mismatch');
        console.log('Public PDF verified:', path.basename(file.filename));
    }
    const response = await fetch('http://127.0.0.1:5000/api/upload', {
        method: 'POST',
        body: (() => {
            const data = new FormData();
            data.append('file', new Blob(['invalid document'], { type: 'application/pdf' }), 'invalid.pdf');
            return data;
        })(),
    });
    if (response.status !== 400) throw Error('Invalid PDF upload was not rejected');
    console.log('Invalid PDF rejection: passed');
})().catch(error => { console.error(error.message); process.exitCode = 1; });
JS

# Verify every public URL before updating point metadata. Vectors stay intact.
docker compose exec -T ai-service python migrate_documents.py --relink
docker compose exec -T ai-service python - <<'PY'
import os
from qdrant_client import QdrantClient
client = QdrantClient(url=os.environ['QDRANT_URL'], api_key=os.environ['QDRANT_API_KEY'])
points, _ = client.scroll('Batas', limit=1, with_vectors=True, with_payload=False)
assert points
vector = points[0].vector
options = {}
if isinstance(vector, dict):
    name, vector = next(iter(vector.items()))
    options['using'] = name
assert client.query_points('Batas', query=vector, limit=1, **options).points
assert client.count('Batas', exact=True).count == 23, 'Unexpected collection count'
print('Vector search and point count: passed')
PY

echo "Migration completed. Previous files and metadata saved in: $backup"
echo 'Keep the Cloudinary originals until you have checked answers and PDF citations in Batas-AI.'
df -h /srv/batas-storage/pdfs /srv/batas-storage/qdrant
