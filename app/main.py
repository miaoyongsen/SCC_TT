from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import sqlite3
from uuid import uuid4
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import AsyncIterator, List, Optional
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect
from starlette.concurrency import run_in_threadpool

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data"))).resolve()
DB_PATH = Path(os.getenv("DB_PATH", str(DATA_DIR / "webhook.db"))).resolve()
LOG_DIR = Path(os.getenv("LOG_DIR", str(BASE_DIR / "logs"))).resolve()
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8081"))
MAX_BODY_BYTES = int(os.getenv("MAX_BODY_BYTES", str(50 * 1024 * 1024)))
QUEUE_MAX_SIZE = int(os.getenv("QUEUE_MAX_SIZE", "5000"))
BATCH_SIZE = int(os.getenv("BATCH_SIZE", "200"))
BATCH_WAIT_MS = int(os.getenv("BATCH_WAIT_MS", "10"))
WEBHOOK_TOKEN = os.getenv("WEBHOOK_TOKEN", "").strip()
TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Asia/Shanghai"))

if MAX_BODY_BYTES < 1 or QUEUE_MAX_SIZE < 1 or BATCH_SIZE < 1 or BATCH_WAIT_MS < 0:
    raise ValueError("MAX_BODY_BYTES, QUEUE_MAX_SIZE and BATCH_SIZE must be positive; BATCH_WAIT_MS cannot be negative")

DATA_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(LOG_DIR / "service.log", encoding="utf-8"),
    ],
)
# Separate, rotating request log: includes errors and wrong URLs, never credentials or payloads.
request_logger = logging.getLogger("scc_tt.requests")
request_logger.setLevel(logging.INFO)
request_logger.propagate = False
request_file = RotatingFileHandler(
    LOG_DIR / "http_requests.log", maxBytes=20 * 1024 * 1024,
    backupCount=5, encoding="utf-8",
)
request_file.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
request_logger.addHandler(request_file)

logger = logging.getLogger("scc_tt")

# Full authenticated MSOC request bodies live outside the rotating summary log.
# Restrict access to the service account; do not persist Authorization headers.
PAYLOAD_DIR = LOG_DIR / "msoc_payloads"
PAYLOAD_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
try:
    PAYLOAD_DIR.chmod(0o700)
except OSError:
    logger.warning("Could not tighten MSOC payload directory permissions")

def _save_request_body(request_id: str, body: bytes) -> None:
    """Preserve the sender's exact body for investigation, even if JSON is invalid."""
    path = PAYLOAD_DIR / (request_id + ".body")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = os.open(str(path), flags, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(body)



def now_local() -> datetime:
    return datetime.now(TIMEZONE)


msoc_logger = logging.getLogger("scc_tt.msoc")
msoc_logger.setLevel(logging.INFO)
msoc_logger.propagate = False
msoc_file = RotatingFileHandler(
    LOG_DIR / "msoc.log", maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8",
)
msoc_file.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
msoc_logger.addHandler(msoc_file)


@dataclass
class Receipt:
    request_id: str
    source: str
    started: float
    size: int = 0
    ticket: str = "-"

    def log(self, level: int, result: str, details: str) -> None:
        msoc_logger.log(
            level, "%s %s request_id=%s src=%s ticket=%s bytes_read=%d elapsed_ms=%.1f %s",
            now_local().isoformat(timespec="milliseconds"), result, self.request_id,
            self.source, self.ticket, self.size, (time.monotonic() - self.started) * 1000, details,
        )


def table_name(month: str) -> str:
    if not re.fullmatch(r"\d{6}", month):
        raise ValueError("month must use YYYYMM format")
    year, mm = int(month[:4]), int(month[4:])
    if year < 2000 or not 1 <= mm <= 12:
        raise ValueError("invalid month")
    return f"webhook_{month}"


@contextmanager
def db_connection():
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level="DEFERRED")
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA synchronous = FULL")
        yield conn
    finally:
        conn.close()


def initialize_database() -> None:
    with db_connection() as conn:
        # Keep all existing monthly tables and records unchanged.
        conn.execute("PRAGMA journal_mode = WAL")
        conn.commit()


def ensure_month_table(conn: sqlite3.Connection, month: str) -> str:
    table = table_name(month)
    conn.execute(
        f'''CREATE TABLE IF NOT EXISTS "{table}" (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            content TEXT NOT NULL,
            received_at TEXT NOT NULL
        )'''
    )
    conn.execute(
        f'CREATE INDEX IF NOT EXISTS "idx_{table}_received_at" '
        f'ON "{table}"(received_at)'
    )
    return table


@dataclass
class PendingItem:
    content: str
    received_at: str
    month: str
    future: asyncio.Future[None]
    receipt: Receipt
    row_id: Optional[int] = None


write_queue: asyncio.Queue[Optional[PendingItem]] = asyncio.Queue(maxsize=QUEUE_MAX_SIZE)
writer_task: Optional[asyncio.Task] = None


def persist_batch(items: List[PendingItem]) -> None:
    # A single transaction for a batch substantially reduces per-event disk overhead.
    with db_connection() as conn:
        for item in items:
            table = ensure_month_table(conn, item.month)
            cursor = conn.execute(
                f'INSERT INTO "{table}" (content, received_at) VALUES (?, ?)',
                (item.content, item.received_at),
            )
            item.row_id = cursor.lastrowid
        conn.commit()


async def database_writer() -> None:
    logger.info(
        "database writer started: queue=%s batch=%s wait_ms=%s",
        QUEUE_MAX_SIZE, BATCH_SIZE, BATCH_WAIT_MS,
    )
    stopping = False
    while not stopping:
        first = await write_queue.get()
        if first is None:
            write_queue.task_done()
            break

        batch = [first]
        deadline = asyncio.get_running_loop().time() + BATCH_WAIT_MS / 1000

        while len(batch) < BATCH_SIZE:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                item = await asyncio.wait_for(write_queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                break
            if item is None:
                write_queue.task_done()
                stopping = True
                break
            batch.append(item)

        try:
            await run_in_threadpool(persist_batch, batch)
        except Exception as exc:
            logger.exception("SQLite batch write failed for %s webhook(s)", len(batch))
            code = getattr(exc, "sqlite_errorname", "-")
            if isinstance(exc, sqlite3.Error) and str(exc) in {
                "database is locked", "database or disk is full", "disk I/O error",
                "unable to open database file", "attempt to write a readonly database",
            }:
                code = str(exc)
            for item in batch:
                item.receipt.log(logging.ERROR, "入库失败", f"status=503 table={table_name(item.month)} "
                                 f"reason={type(exc).__name__} code={code}")
                if not item.future.done():
                    item.future.set_exception(exc)
        else:
            logger.info("SQLite batch committed: count=%s remaining_queue=%s", len(batch), write_queue.qsize())
            # Resolve HTTP requests only after SQLite transaction commit succeeds.
            for item in batch:
                item.receipt.log(logging.INFO, "入库成功", f"table={table_name(item.month)} id={item.row_id}")
                if not item.future.done():
                    item.future.set_result(None)
        finally:
            for _ in batch:
                write_queue.task_done()

    logger.info("database writer stopped")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    global writer_task
    initialize_database()
    if not WEBHOOK_TOKEN:
        logger.warning("WEBHOOK_TOKEN is not configured; webhook endpoint accepts unauthenticated requests")
    writer_task = asyncio.create_task(database_writer(), name="sqlite-batch-writer")
    logger.info("SCC_TT started; database=%s", DB_PATH)
    try:
        yield
    finally:
        # Drain accepted events and flush them before process shutdown.
        await write_queue.put(None)
        if writer_task is not None:
            await writer_task
            writer_task = None


app = FastAPI(title="SCC_TT Webhook Receiver", version="1.1.0", lifespan=lifespan)

from .waf_proxy import router as waf_router
app.include_router(waf_router)

from .asset_proxy import router as asset_router
app.include_router(asset_router)


@app.middleware("http")
async def log_http_requests(request: Request, call_next):
    started = time.monotonic()
    peer = request.client
    remote = peer.host if peer else "unknown"
    port = peer.port if peer else "unknown"
    # Never log Authorization, cookies, query strings, or request bodies.
    method = request.method
    path = request.url.path.replace("\\n", "?").replace("\\r", "?")[:500]
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    except Exception:
        request_logger.exception(
            "HTTP ERROR src=%s:%s method=%s path=%s elapsed_ms=%.1f",
            remote, port, method, path, (time.monotonic() - started) * 1000,
        )
        raise
    finally:
        request_logger.info(
            "HTTP src=%s:%s method=%s path=%s status=%s elapsed_ms=%.1f",
            remote, port, method, path, status, (time.monotonic() - started) * 1000,
        )


@app.post("/scc_msoc/log")
async def receive_webhook(
    request: Request,
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
) -> JSONResponse:
    # Reject unauthorized clients before creating ANY MSOC receipt or body file.
    if WEBHOOK_TOKEN:
        scheme, separator, supplied = (authorization or "").partition(" ")
        if not separator or scheme.lower() != "bearer" or supplied.strip() != WEBHOOK_TOKEN:
            raise HTTPException(status_code=401, detail="invalid bearer token")
    receipt = Receipt(uuid4().hex, request.client.host if request.client else "unknown", time.monotonic())
    receipt.log(logging.INFO, "收到请求", "POST /scc_msoc/log")
    try:
        response = await process_webhook(request, authorization, receipt)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "X-Request-ID": receipt.request_id}
        receipt.log(logging.ERROR if exc.status_code >= 500 else logging.WARNING,
                    "接收失败", f"status={exc.status_code} reason={exc.detail}")
        raise
    except ClientDisconnect:
        receipt.log(logging.WARNING, "接收失败", "reason=client_disconnected")
        raise
    except asyncio.CancelledError:
        receipt.log(logging.WARNING, "请求取消", "reason=request_cancelled")
        raise
    except Exception as exc:
        receipt.log(logging.ERROR, "接收失败", f"status=500 reason={type(exc).__name__}")
        raise
    response.headers["X-Request-ID"] = receipt.request_id
    receipt.log(logging.INFO, "接收成功", f"status={response.status_code}")
    return response


async def process_webhook(request: Request, authorization: Optional[str], receipt: Receipt) -> JSONResponse:
    if WEBHOOK_TOKEN:
        scheme, separator, supplied_token = (authorization or "").partition(" ")
        if not separator or scheme.lower() != "bearer" or supplied_token.strip() != WEBHOOK_TOKEN:
            raise HTTPException(status_code=401, detail="invalid bearer token")

    # Enforce limit while streaming: an oversized client cannot force an
    # unbounded request.body() allocation before the size check.
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_size = int(content_length)
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid Content-Length")
        if declared_size > MAX_BODY_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"payload too large; limit is {MAX_BODY_BYTES} bytes",
            )
    chunks = []
    async for chunk in request.stream():
        receipt.size += len(chunk)
        if receipt.size > MAX_BODY_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"payload too large; limit is {MAX_BODY_BYTES} bytes",
            )
        chunks.append(chunk)
    if receipt.size == 0:
        raise HTTPException(status_code=400, detail="empty request body")
    body = b"".join(chunks)
    # Persist body before validation: HTTP 400/422 still has a diagnostic body.
    # An audit-file problem must not prevent normal webhook delivery.
    try:
        await run_in_threadpool(_save_request_body, receipt.request_id, body)
        receipt.log(logging.INFO, "请求体已记录", f"body_file={receipt.request_id}.body body_bytes={len(body)}")
    except Exception:
        logger.exception("Failed to save authenticated MSOC body request_id=%s", receipt.request_id)
        receipt.log(logging.ERROR, "请求体记录失败", "reason=audit_file_write_failure")

    # Require a JSON object, but allow arbitrary keys and JSON values.
    # Preserve old sender compatibility for unescaped newlines and tabs.
    try:
        content = body.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="request body must be UTF-8")
    def reject_non_json_constant(value: str):
        raise ValueError("invalid JSON constant: " + value)

    try:
        payload = json.loads(content, parse_constant=reject_non_json_constant)
    except (ValueError, RecursionError):
        try:
            payload = json.loads(content, strict=False, parse_constant=reject_non_json_constant)
            content = json.dumps(payload, ensure_ascii=False)
            try:
                content.encode("utf-8")
            except UnicodeEncodeError:
                content = json.dumps(payload, ensure_ascii=True)
        except (ValueError, RecursionError):
            raise HTTPException(status_code=400, detail="invalid JSON; expected a JSON object")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="request body must be a JSON object")

    ticket = payload.get("ticket_identifier")
    if isinstance(ticket, str) and re.fullmatch(r"[0-9]{1,20}-[0-9]{1,20}", ticket):
        receipt.ticket = ticket

    received_dt = now_local()
    received_at = received_dt.isoformat(timespec="milliseconds")
    month = received_dt.strftime("%Y%m")
    future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    item = PendingItem(content, received_at, month, future, receipt)

    try:
        # Bounded queue provides backpressure. Do not acknowledge until the
        # background writer confirms that the SQLite transaction has committed.
        await write_queue.put(item)
        await future
        return JSONResponse(
            status_code=200,
            content={"ok": True, "received_at": received_at, "persisted": True},
        )
    except sqlite3.Error:
        logger.exception("failed to persist webhook payload")
        raise HTTPException(
            status_code=503,
            detail="storage temporarily unavailable; payload was not confirmed persisted",
            headers={"Retry-After": "2"},
        )
    except Exception:
        logger.exception("unexpected webhook receive/persist failure")
        raise HTTPException(
            status_code=503,
            detail="receiver temporarily unavailable; payload persistence was not confirmed",
            headers={"Retry-After": "2"},
        )
