import os
import requests
import argparse
from pathlib import Path
import tempfile
from urllib.parse import unquote, urlparse
from document_storage import document_path, document_url
from dotenv import load_dotenv
from langchain_google_genai import GoogleGenerativeAIEmbeddings
from langchain_community.document_loaders import PyMuPDFLoader
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_qdrant import QdrantVectorStore
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, VectorParams
import fitz
import pytesseract
from PIL import Image
from langchain_core.documents import Document
import sys
import io
import gc
import re
import time
import hashlib
from indexing import index_chunks

load_dotenv()


def safe_remove(path):
    """Best-effort temp-file cleanup. On Windows PyMuPDF can hold the file handle
    briefly after processing, so a naive os.remove raises WinError 32. Retry with
    a gc pass, and never let cleanup failure abort a document that already
    ingested successfully."""
    for _ in range(4):
        try:
            if os.path.exists(path):
                os.remove(path)
            return
        except Exception:
            gc.collect()
            time.sleep(0.25)


def derive_title(source: str) -> str:
    """Human-readable document title from a raw PDF filename.

    Kept in sync with ai_service/chat.py so citations render consistently.
    """
    if not source:
        return "Unknown document"
    base = re.sub(r"\.pdf$", "", source, flags=re.IGNORECASE)
    base = base.replace("_", " ").replace("-", " ")
    base = re.sub(r"\s+", " ", base).strip()
    return base or source


def tag_chunk_metadata(chunk, source_name, url):
    """Attach source, url, a clean title, and a 1-safe integer page to a chunk."""
    chunk.metadata['source'] = source_name
    chunk.metadata['url'] = url
    chunk.metadata['title'] = derive_title(source_name)
    page = chunk.metadata.get('page')
    if page is not None:
        try:
            chunk.metadata['page'] = int(page)
        except (TypeError, ValueError):
            pass
    return chunk

if sys.platform == 'win32':
    pytesseract.pytesseract.tesseract_cmd = r'C:\Program Files\Tesseract-OCR\tesseract.exe'
else:
    pytesseract.pytesseract.tesseract_cmd = '/usr/bin/tesseract'

embeddings = GoogleGenerativeAIEmbeddings(
    model="gemini-embedding-2",
    google_api_key=os.getenv("GOOGLE_API_KEY")
)

COLLECTION_NAME = "Batas"
VECTOR_SIZE = 3072  # gemini-embedding-2 output dimension

def get_qdrant_client():
    return QdrantClient(
        url=os.getenv("QDRANT_URL"),
        api_key=os.getenv("QDRANT_API_KEY")
    )

def ensure_collection_exists(client):
    """Create the Qdrant collection if it doesn't already exist."""
    existing = [c.name for c in client.get_collections().collections]
    if COLLECTION_NAME not in existing:
        print(f"📦 Collection '{COLLECTION_NAME}' not found. Creating it...")
        client.create_collection(
            collection_name=COLLECTION_NAME,
            vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)
        )
        print(f"✅ Collection '{COLLECTION_NAME}' created!")
    else:
        print(f"✅ Collection '{COLLECTION_NAME}' already exists.")

def process_and_split_pdf(file_path):
    """Extract text with an intelligent page-by-page OCR fallback."""
    loader = PyMuPDFLoader(file_path)
    docs = loader.load()
    
    pdf_document = fitz.open(file_path)

    for i, doc in enumerate(docs):
        # A standard legal page has 1500+ characters. 
        # If PyMuPDF extracts less than 800, it's likely a scan hiding an image layer.
        if len(doc.page_content.strip()) < 800:
            print(f"📸 Page {i + 1} has suspiciously low text count. Forcing Tesseract OCR...")
            page = pdf_document.load_page(i)
            # 300 DPI + Grayscale drastically improves Tesseract's reading accuracy
            pix = page.get_pixmap(dpi=300, colorspace=fitz.csGRAY)
            img_bytes = pix.tobytes("jpeg")
            img = Image.open(io.BytesIO(img_bytes))
            
            # Extract the hidden text from the pixels
            ocr_text = pytesseract.image_to_string(img)
            
            # Combine whatever tiny text layer existed with the fresh OCR data
            doc.page_content = doc.page_content + "\n\n" + ocr_text
            
            img.close()
            del pix, img_bytes, img, page
            gc.collect()

    pdf_document.close()
    del pdf_document

    # Increased chunk size and overlap to prevent slicing paragraphs in half!
    text_splitter = RecursiveCharacterTextSplitter(chunk_size=1500, chunk_overlap=300)
    chunks = text_splitter.split_documents(docs)

    # Release the loader/parser handle so the temp file can be deleted on Windows.
    del loader, docs
    gc.collect()

    return chunks

def add_single_document(url, local_filename=None, source_name=None, progress=None):
    """Triggered by Node.js when a new file is uploaded. Appends to existing collection."""
    print(f"Processing uploaded document: {source_name or local_filename or url}", flush=True)
    temp_pdf_path = None

    try:
        if local_filename:
            file_path = document_path(local_filename)
            url = document_url(local_filename)
        else:
            response = requests.get(url, timeout=60)
            response.raise_for_status()
            with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as stream:
                temp_pdf_path = stream.name
                stream.write(response.content)
            file_path = temp_pdf_path

        new_chunks = process_and_split_pdf(str(file_path))
        real_filename = source_name or unquote(urlparse(url).path.split('/')[-1])
        new_chunks = [c for c in new_chunks if c.page_content.strip()]
        for chunk in new_chunks:
            tag_chunk_metadata(chunk, real_filename, url)
        if not new_chunks:
            raise ValueError("No usable text extracted from document.")

        client = get_qdrant_client()
        ensure_collection_exists(client)

        print(f"💉 Uploading {len(new_chunks)} new chunks to Qdrant...")
        vectorstore = QdrantVectorStore(
            client=client,
            collection_name=COLLECTION_NAME,
            embedding=embeddings
        )
        document_hash = hashlib.sha256(Path(file_path).read_bytes()).hexdigest()
        index_chunks(vectorstore, new_chunks, document_hash, progress)
        print("✅ Success: Qdrant updated with new document chunks!")
        return len(new_chunks)

    except Exception as e:
        print(f"❌ Failed to update Qdrant: {e}")
        raise
    finally:
        if temp_pdf_path:
            safe_remove(temp_pdf_path)


def run_master_sync(folder_name="Batas"):
    """
    Startup sync: reads PDFs from local storage and uploads them to Qdrant.
    Safe to re-run — if the collection already has data, it skips re-ingestion.
    """
    print("Checking the local document index...")

    client = get_qdrant_client()
    ensure_collection_exists(client)

    # Skip re-ingestion if the collection already has vectors
    count = client.count(collection_name=COLLECTION_NAME).count
    if count > 0:
        print(f"⚡ Qdrant already has {count} vectors. Skipping master sync — data is persistent!")
        return

    root = Path(os.getenv('DOCUMENTS_DIR', './documents'))
    pdf_urls = [document_url(path.name) for path in sorted(root.glob('*.pdf'))]

    if not pdf_urls:
        print("No PDFs found in local storage. Exiting.")
        return

    print(f"📚 Found {len(pdf_urls)} PDFs. Starting ingestion into Qdrant...")

    vectorstore = QdrantVectorStore(
        client=client,
        collection_name=COLLECTION_NAME,
        embedding=embeddings
    )

    for index, url in enumerate(pdf_urls):
        print(f"⬇️ [{index + 1}/{len(pdf_urls)}] Downloading: {url.split('/')[-1]}")
        # Unique temp name per document so a lingering file handle can never make
        # one document clobber the next.
        temp_pdf_path = None
        try:
            real_filename = unquote(urlparse(url).path.split('/')[-1])
            file_path = document_path(real_filename)
            splits = process_and_split_pdf(str(file_path))
            splits = [s for s in splits if s.page_content.strip()]
            for chunk in splits:
                tag_chunk_metadata(chunk, real_filename, url)
            if splits:
                print(f"   💉 Uploading {len(splits)} chunks to Qdrant...")
                document_hash = hashlib.sha256(Path(file_path).read_bytes()).hexdigest()
                index_chunks(vectorstore, splits, document_hash)
                print(f"   ✅ Done!")
            else:
                print(f"   ⚠️ No usable text extracted — skipped.")

            del splits
            gc.collect()

        except Exception as e:
            print(f"⚠️ Failed to process {url}. Error: {e}")
        finally:
            if temp_pdf_path:
                safe_remove(temp_pdf_path)

    final_count = client.count(collection_name=COLLECTION_NAME).count
    print(f"\n✅ SUCCESS: Master sync complete! Qdrant now has {final_count} vectors.")


def reset_collection():
    """Delete the Qdrant collection so the next sync re-embeds everything fresh."""
    client = get_qdrant_client()
    existing = [c.name for c in client.get_collections().collections]
    if COLLECTION_NAME in existing:
        print(f"Deleting collection '{COLLECTION_NAME}'...")
        client.delete_collection(COLLECTION_NAME)
        print("Collection deleted.")
    else:
        print(f"Collection '{COLLECTION_NAME}' does not exist yet - nothing to delete.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument('--url', type=str, help='PDF URL for single file ingestion')
    parser.add_argument('--local-filename', help='Retry a saved PDF without uploading it again')
    parser.add_argument('--source-name', help='Original display filename for a saved PDF')
    parser.add_argument('--reset', action='store_true',
                        help='Delete the Qdrant collection, then re-ingest every local PDF')
    args = parser.parse_args()

    if args.local_filename:
        add_single_document(document_url(args.local_filename), args.local_filename, args.source_name)
    elif args.url:
        add_single_document(args.url)
    elif args.reset:
        reset_collection()
        run_master_sync()
    else:
        run_master_sync()

    print("Ingestion finished!")
    sys.stdout.flush()
    os._exit(0)
