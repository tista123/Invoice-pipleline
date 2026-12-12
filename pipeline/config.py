import os
from pathlib import Path
from decimal import Decimal

from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv(
    "DATABASE_URL", "postgresql+psycopg://invoices@localhost:5433/invoices"
)
DATA_DIR = Path(os.getenv("DATA_DIR", Path(__file__).resolve().parent.parent / "data")).resolve()
INBOX_DIR = DATA_DIR / "inbox"
INVOICE_DIR = DATA_DIR / "invoices"
REJECTED_DIR = DATA_DIR / "rejected"
DUPLICATE_DIR = DATA_DIR / "duplicates"
MAX_DOCUMENT_BYTES = int(os.getenv("MAX_DOCUMENT_BYTES", str(20 * 1024 * 1024)))
MAX_PDF_PAGES = int(os.getenv("MAX_PDF_PAGES", "100"))
MAX_IMAGE_PIXELS = int(os.getenv("MAX_IMAGE_PIXELS", "40000000"))
MAX_FILES_PER_SCAN = int(os.getenv("MAX_FILES_PER_SCAN", "100"))
WATCH_POLL_SECONDS = float(os.getenv("WATCH_POLL_SECONDS", "2"))
MAX_PROCESSING_ATTEMPTS = int(os.getenv("MAX_PROCESSING_ATTEMPTS", "3"))
RETRY_BASE_SECONDS = float(os.getenv("RETRY_BASE_SECONDS", "10"))
JOB_LEASE_SECONDS = int(os.getenv("JOB_LEASE_SECONDS", "120"))
AUTO_ACCEPT_ENABLED = os.getenv("AUTO_ACCEPT_ENABLED", "false").lower() in {"1", "true", "yes"}
_tolerance = os.getenv("AMOUNT_TOLERANCE", "").strip()
AMOUNT_TOLERANCE = Decimal(_tolerance) if _tolerance else None
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "60"))
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "http://localhost:11434/v1")
LLM_API_KEY = os.getenv("LLM_API_KEY", "ollama")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen2.5:7b")
PRICE_IN_PER_M = float(os.getenv("PRICE_IN_PER_M", "0"))
PRICE_OUT_PER_M = float(os.getenv("PRICE_OUT_PER_M", "0"))

if (
    MAX_DOCUMENT_BYTES < 1 or MAX_PDF_PAGES < 1
    or MAX_IMAGE_PIXELS < 1 or MAX_FILES_PER_SCAN < 1
):
    raise ValueError("Document size, page, and pixel limits must be positive.")
if WATCH_POLL_SECONDS <= 0 or MAX_PROCESSING_ATTEMPTS < 1 or JOB_LEASE_SECONDS < 1:
    raise ValueError("Worker polling, retries, and lease settings must be positive.")
if RETRY_BASE_SECONDS < 0 or LLM_TIMEOUT_SECONDS <= 0:
    raise ValueError("Retry delay must be nonnegative and model timeout must be positive.")
if AMOUNT_TOLERANCE is not None and (
    not AMOUNT_TOLERANCE.is_finite() or AMOUNT_TOLERANCE < 0
):
    raise ValueError("AMOUNT_TOLERANCE must be nonnegative.")
