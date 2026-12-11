from fastapi import FastAPI, BackgroundTasks
from pydantic import BaseModel
import uvicorn
from bulk_ingest import add_single_document, run_master_sync
from chat import ask_batas_api, ACTIVE_MODEL
import threading
import uuid
import logging
from document_storage import document_path
from fastapi import HTTPException

app = FastAPI()
ingest_jobs = {}
jobs_lock = threading.Lock()
worker_lock = threading.Lock()


def run_ingest_job(job_id, req):
    def update(**values):
        with jobs_lock:
            ingest_jobs[job_id].update(values)

    with worker_lock:
        update(status="processing")
        try:
            count = add_single_document(
                req.url, req.local_filename, req.source_name,
                progress=lambda done, total: update(completed_chunks=done, total_chunks=total),
            )
            update(status="completed", completed_chunks=count, total_chunks=count)
        except Exception:
            logging.exception("Document indexing failed for job %s", job_id)
            update(status="failed", error="Indexing failed. The PDF is saved. Contact the administrator to retry processing.")

class AskRequest(BaseModel):
    question: str

class IngestRequest(BaseModel):
    url: str
    local_filename: str | None = None
    source_name: str | None = None

# 1. FIXED: Render requires a valid root path check to properly map public routing
@app.get("/")
def read_root():
    return {
        "status": "ok", 
        "service": "batas-ai-python-microservice",
        "active_model": ACTIVE_MODEL
    }

# 2. FIXED: Standardized application tracking health check
@app.get("/health")
def health():
    return {"status": "ok"}

@app.post("/chat")
def chat(req: AskRequest):
    result = ask_batas_api(req.question)
    return result

# 3. UPGRADE: Replaced manual threading with FastAPI native BackgroundTasks 
# to ensure cleaner memory recycling and prevent request thread leaks on Render.
@app.post("/ingest")
def ingest(req: IngestRequest, background_tasks: BackgroundTasks):
    if not req.local_filename:
        raise HTTPException(status_code=400, detail="A local document filename is required.")
    try:
        document_path(req.local_filename)
    except ValueError:
        raise HTTPException(status_code=400, detail="Local PDF is unavailable.")
    job_id = str(uuid.uuid4())
    with jobs_lock:
        # Retain a bounded set of results; active work is never evicted.
        if len(ingest_jobs) >= 200:
            for old_id, job in list(ingest_jobs.items()):
                if job["status"] in ("completed", "failed"):
                    del ingest_jobs[old_id]
                    if len(ingest_jobs) < 200:
                        break
        if len(ingest_jobs) >= 200:
            raise HTTPException(status_code=429, detail="The processing queue is full. Try again later.")
        ingest_jobs[job_id] = {"status": "queued", "completed_chunks": 0, "total_chunks": None}
    background_tasks.add_task(run_ingest_job, job_id, req)
    return {"status": "queued", "job_id": job_id}


@app.get("/ingest/{job_id}")
def get_ingest_status(job_id: uuid.UUID):
    with jobs_lock:
        job = ingest_jobs.get(str(job_id))
        if job is None:
            raise HTTPException(status_code=404, detail="Processing status is unavailable. The service may have restarted.")
        return dict(job)

@app.get("/model")
def get_model():
    return {"model": ACTIVE_MODEL}

# 4. LIFECYCLE: Executes the master database validation instantly upon boot
@app.on_event("startup")
async def startup_event():
    thread = threading.Thread(target=run_master_sync)
    thread.daemon = True
    thread.start()

if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False)
