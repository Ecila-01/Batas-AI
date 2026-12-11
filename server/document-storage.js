const fs = require('node:fs');
const path = require('node:path');
const { randomUUID } = require('node:crypto');
const multer = require('multer');

const directory = path.resolve(process.env.DOCUMENTS_DIR || './documents');
fs.mkdirSync(directory, { recursive: true });
const publicBase = (process.env.PUBLIC_API_URL || 'http://localhost:5000').replace(/\/$/, '');
const origin = new URL(publicBase);
if (!['http:', 'https:'].includes(origin.protocol)) {
    throw new Error('PUBLIC_API_URL must be an HTTP or HTTPS URL.');
}

const upload = multer({
    storage: multer.diskStorage({
        destination: directory,
        filename(req, file, callback) {
            const stem = path.basename(file.originalname, '.pdf')
                .replace(/[^a-zA-Z0-9_-]/g, '_').slice(0, 100) || 'document';
            callback(null, `${stem}-${randomUUID()}.pdf`);
        },
    }),
    limits: { fileSize: 25 * 1024 * 1024, files: 1, fields: 5 },
    fileFilter(req, file, callback) {
        if (file.mimetype !== 'application/pdf' || !/\.pdf$/i.test(file.originalname)) {
            return callback(Object.assign(new Error('Only PDF files are allowed.'), { status: 400 }));
        }
        callback(null, true);
    },
});

function receivePdf(req, res, next) {
    upload.single('file')(req, res, (error) => {
        if (error) {
            const status = error.code === 'LIMIT_FILE_SIZE' ? 413
                : ['ENOSPC', 'EDQUOT'].includes(error.code) ? 507 : error.status || 400;
            return res.status(status).json({ error: status === 507
                ? 'Document storage is full.' : error.code === 'LIMIT_FILE_SIZE'
                    ? 'PDF files must be 25 MB or smaller.' : 'Could not accept this PDF upload.' });
        }
        if (!req.file) return res.status(400).json({ error: 'Select a PDF file to upload.' });
        let descriptor;
        try {
            descriptor = fs.openSync(req.file.path, 'r');
            const header = Buffer.alloc(1024);
            const size = fs.readSync(descriptor, header, 0, header.length, 0);
            if (!header.subarray(0, size).includes(Buffer.from('%PDF-'))) {
                fs.unlinkSync(req.file.path);
                return res.status(400).json({ error: 'The uploaded file is not a PDF.' });
            }
        } catch (err) {
            try { fs.unlinkSync(req.file.path); } catch (_) { /* Cleanup is best effort. */ }
            return res.status(500).json({ error: 'Could not validate the uploaded PDF.' });
        } finally {
            if (descriptor !== undefined) fs.closeSync(descriptor);
        }
        next();
    });
}

function servePdf(req, res, next) {
    const name = req.params.filename;
    if (!/^[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\.pdf$/i.test(name)) return res.sendStatus(404);
    res.set('X-Content-Type-Options', 'nosniff');
    res.type('application/pdf');
    res.sendFile(name, { root: directory, dotfiles: 'deny' }, (error) => {
        if (error && !res.headersSent) {
            if (error.status === 404 || error.code === 'ENOENT') return res.sendStatus(404);
            next(error);
        }
    });
}

const publicUrl = (filename) => `${publicBase}/api/documents/${encodeURIComponent(filename)}`;
function localizeSources(sources) {
    const manifestPath = path.join(directory, '.migration-manifest.json');
    if (!fs.existsSync(manifestPath)) return sources;
    const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
    const mapping = new Map(manifest.files.map(file => [file.old_url, publicUrl(file.filename)]));
    return (sources || []).map(source => ({ ...source, url: mapping.get(source.url) || source.url }));
}
module.exports = { receivePdf, servePdf, publicUrl, localizeSources };
