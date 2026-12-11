require('dotenv').config();
const express = require('express');
const cors = require('cors');
const path = require('path');
const mongoose = require('mongoose');

const { receivePdf, servePdf, publicUrl, localizeSources } = require('./document-storage');

const app = express();
let isSystemInitializing = true;


const AI_SERVICE_URL = process.env.AI_SERVICE_URL || 'http://localhost:8000';
// Trust the production Vercel URL(s) and your local development URL.
// CLIENT_URL may be a single origin or a comma-separated list of origins.
const allowedOrigins = [
    ...(process.env.CLIENT_URL ? process.env.CLIENT_URL.split(',').map(o => o.trim()).filter(Boolean) : []),
    'http://localhost:5173'
];

app.use(cors({
    origin: function (origin, callback) {
        // Allow requests with no origin (like mobile apps or curl) or if it's in our allowed list
        if (!origin || allowedOrigins.indexOf(origin) !== -1) {
            callback(null, true);
        } else {
            callback(new Error('Not allowed by CORS'));
        }
    }
}));
app.use(express.json());

// ==========================================
// 1. MONGODB CONFIGURATION & SCHEMA
// ==========================================
mongoose.connect(process.env.MONGO_URI)
    .then(() => console.log('✅ Connected to MongoDB Atlas'))
    .catch(err => console.error('❌ MongoDB Connection Error:', err));

const chatSchema = new mongoose.Schema({
    sessionId: String,
    question: String,
    answer: String,
    sources: { type: Array, default: [] },
    createdAt: { type: Date, default: Date.now, expires: 86400 }
});

const Chat = mongoose.model('Chat', chatSchema);

// ==========================================
// 2. DOCUMENT STORAGE
// ==========================================
app.get('/api/documents/:filename', servePdf);

// ==========================================
// 3. HELPER: Poll Python service until ready
// ==========================================
async function waitForAiService() {
    console.log("⏳ Waiting for AI service to be ready...");
    while (true) {
        try {
            const res = await fetch(`${AI_SERVICE_URL}/health`);
            if (res.ok) {
                console.log("✅ AI service is ready!");
                return;
            }
        } catch (e) {
            // Still starting up
        }
        await new Promise(r => setTimeout(r, 3000)); // Retry every 3s
    }
}

// ==========================================
// 4. API ENDPOINTS
// ==========================================

// Fetch the active AI Model from Python service
app.get('/api/model', async (req, res) => {
    try {
        const response = await fetch(`${AI_SERVICE_URL}/model`);
        const data = await response.json();
        res.json({ model: data.model || 'Unknown Model', isInitializing: isSystemInitializing });
    } catch (error) {
        res.json({ model: 'Unknown Model', isInitializing: isSystemInitializing });
    }
});

// Ping Endpoint to keep the free server awake!
app.get('/api/ping', (req, res) => {
    res.status(200).send("pong");
});

// Store the PDF before submitting it for background ingestion.
app.post('/api/upload', receivePdf, async (req, res) => {
    const url = publicUrl(req.file.filename);
    try {
        const response = await fetch(AI_SERVICE_URL + '/ingest', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                url,
                local_filename: req.file.filename,
                source_name: req.file.originalname,
            }),
            signal: AbortSignal.timeout(15000),
        });
        if (!response.ok) throw new Error('Ingestion service rejected the request.');
        const ingestion = await response.json();
        res.json({
            message: 'PDF uploaded. Processing has started.',
            filename: req.file.originalname,
            url,
            job_id: ingestion.job_id,
        });
    } catch (error) {
        console.error('Ingestion submission failed:', error.message);
        res.status(502).json({
            error: 'The PDF was saved, but processing could not be confirmed. Contact the administrator before uploading it again.',
            url,
        });
    }
});

app.get('/api/ingest/:jobId', async (req, res) => {
    const { jobId } = req.params;
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(jobId)) {
        return res.status(400).json({ error: 'Invalid processing reference.' });
    }
    try {
        const response = await fetch(`${AI_SERVICE_URL}/ingest/${jobId}`, {
            signal: AbortSignal.timeout(10000),
        });
        const data = await response.json();
        if (!response.ok) {
            return res.status(response.status).json({ error: data.detail || 'Processing status is unavailable.' });
        }
        res.json(data);
    } catch {
        res.status(502).json({ error: 'Cannot check processing status. The PDF may still be processing.' });
    }
});

// Fetch Chat History Route
app.get('/api/history/:sessionId', async (req, res) => {
    try {
        const { sessionId } = req.params;
        const history = await Chat.find({ sessionId: sessionId }).sort({ createdAt: 1 });
        res.json(history.map(chat => ({ ...chat.toObject(), sources: localizeSources(chat.sources) })));
    } catch (error) {
        console.error("❌ Error fetching history:", error);
        res.status(500).json({ error: "Failed to load history" });
    }
});

// Delete History
app.delete('/api/history/:sessionId', async (req, res) => {
    try {
        const { sessionId } = req.params;
        await Chat.deleteMany({ sessionId: sessionId });
        console.log(`🗑️ Cleared history for session: ${sessionId}`);
        res.json({ message: "History cleared successfully" });
    } catch (error) {
        console.error("❌ Error clearing history:", error);
        res.status(500).json({ error: "Failed to clear history" });
    }
});

// Chat Route
app.post('/api/ask', async (req, res) => {
    if (isSystemInitializing) {
        return res.status(503).json({
            answer: "Batas AI is currently initializing the database from the cloud. Please wait about 2 minutes and try asking again!",
            sources: []
        });
    }

    const { question: userQuestion, sessionId } = req.body;

    if (!userQuestion || !sessionId) {
        return res.status(400).json({ error: "Missing question or session ID" });
    }

    console.log(`\nUser [${sessionId}] asked: "${userQuestion}"`);
    console.log("Forwarding to AI service...");

    try {
        const aiResponse = await fetch(`${AI_SERVICE_URL}/chat`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ question: userQuestion })
        });

        const data = await aiResponse.json();
        const finalAnswer = data.answer || "I couldn't generate a response.";
        const sources = data.sources || [];

        console.log("✅ Successfully generated response!");

        // Save to MongoDB
        try {
            const newChat = new Chat({
                sessionId: sessionId,
                question: userQuestion,
                answer: finalAnswer,
                sources: sources
            });
            await newChat.save();
            console.log("💾 Chat successfully saved to database!");
        } catch (dbError) {
            console.error("❌ Failed to save chat to DB:", dbError);
        }

        res.json({ answer: finalAnswer, sources: sources });

    } catch (error) {
        console.error('❌ AI service error:', error);
        res.status(500).json({
            answer: "Error: Cannot reach the AI service. Please try again.",
            sources: []
        });
    }
});

// ==========================================
// 5. PRODUCTION-READY NETWORK BINDINGS
// ==========================================
const PORT = process.env.PORT || 5000;
const HOST = process.env.NODE_ENV === 'production' ? '0.0.0.0' : 'localhost';

app.listen(PORT, HOST, async () => {
    const displayHost = HOST === '0.0.0.0' ? 'Cloud Environment' : HOST;
    console.log(`🚀 Batas API Server is live at http://${displayHost}:${PORT}`);
    console.log(`🔗 AI Service URL: ${AI_SERVICE_URL}`);

    // Wait for Python service to finish its startup sync
    await waitForAiService();
    isSystemInitializing = false;
    console.log("⚡ [SYSTEM READY]: AI service confirmed ready. Batas is now unlocked!");
});
