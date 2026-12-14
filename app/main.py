from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import AsyncIterator, List, Optional
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data"))).resolve()
DB_PATH = Path(os.getenv("DB_PATH", str(DATA_DIR / "webhook.db"))).resolve()
LOG_DIR = Path(os.getenv("LOG_DIR", str(BASE_DIR / "logs"))).resolve()
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8081"))
MAX_BODY_BYTES = int(os.getenv("MAX_BODY_BYTES", str(10 * 1024 * 1024)))
QUEUE_MAX_SIZE = int(os.getenv("QUEUE_MAX_SIZE", "5000"))
BATCH_SIZE = int(os.getenv("BATCH_SIZE", "200"))
BATCH_WAIT_MS = int(os.getenv("BATCH_WAIT_MS", "10"))
WEBHOOK_TOKEN = os.getenv("WEBHOOK_TOKEN", "").strip()
TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Asia/Shanghai"))

if QUEUE_MAX_SIZE < 1 or BATCH_SIZE < 1 or BATCH_WAIT_MS < 0:
    raise ValueError("QUEUE_MAX_SIZE and BATCH_SIZE must be positive; BATCH_WAIT_MS cannot be negative")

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


def now_local() -> datetime:
    return datetime.now(TIMEZONE)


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
        conn.execute("PRAGMA journal_mode = WAL")
        # Upgrade existing monthly tables in place, preserving every old row.
        names = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name GLOB 'webhook_[0-9][0-9][0-9][0-9][0-9][0-9]'"
        ).fetchall()
        for (name,) in names:
            month = name[len("webhook_"): ]
            try:
                table_name(month)
            except ValueError:
                continue
            columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{name}")')}
            if "logdata" not in columns:
                conn.execute(f'ALTER TABLE "{name}" ADD COLUMN logdata TEXT')
        conn.commit()


def ensure_month_table(conn: sqlite3.Connection, month: str) -> str:
    table = table_name(month)
    conn.execute(
        f'''CREATE TABLE IF NOT EXISTS "{table}" (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            content TEXT NOT NULL,
            received_at TEXT NOT NULL,
            logdata TEXT
        )'''
    )
    # Non-destructive schema migration for existing monthly tables.
    columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
    if "logdata" not in columns:
        conn.execute(f'ALTER TABLE "{table}" ADD COLUMN logdata TEXT')
    conn.execute(
        f'CREATE INDEX IF NOT EXISTS "idx_{table}_received_at" '
        f'ON "{table}"(received_at)'
    )
    return table


@dataclass
class PendingItem:
    content: str
    logdata: str
    received_at: str
    month: str
    future: asyncio.Future[None]


write_queue: asyncio.Queue[Optional[PendingItem]] = asyncio.Queue(maxsize=QUEUE_MAX_SIZE)
writer_task: Optional[asyncio.Task] = None


def persist_batch(items: List[PendingItem]) -> None:
    # A single transaction for a batch substantially reduces per-event disk overhead.
    with db_connection() as conn:
        for item in items:
            table = ensure_month_table(conn, item.month)
            conn.execute(
                f'INSERT INTO "{table}" (content, received_at, logdata) VALUES (?, ?, ?)',
                (item.content, item.received_at, item.logdata),
            )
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
            for item in batch:
                if not item.future.done():
                    item.future.set_exception(exc)
        else:
            logger.info("SQLite batch committed: count=%s remaining_queue=%s", len(batch), write_queue.qsize())
            # Resolve HTTP requests only after SQLite transaction commit succeeds.
            for item in batch:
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
    if WEBHOOK_TOKEN:
        scheme, separator, supplied_token = (authorization or "").partition(" ")
        if not separator or scheme.lower() != "bearer" or supplied_token.strip() != WEBHOOK_TOKEN:
            raise HTTPException(status_code=401, detail="invalid bearer token")

    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail=f"payload too large; limit is {MAX_BODY_BYTES} bytes")
    if not body:
        raise HTTPException(status_code=400, detail="empty request body")

    # Require a single, nonempty logdata field; preserve the raw JSON for readers.
    try:
        content = body.decode("utf-8")
        payload = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="request body must be valid UTF-8 JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="request body must be a JSON object")
    if set(payload) != {"logdata"}:
        raise HTTPException(status_code=422, detail="only logdata is supported")
    logdata = payload["logdata"]
    if not isinstance(logdata, str) or not logdata.strip():
        raise HTTPException(status_code=422, detail="logdata must be a nonempty string")

    received_dt = now_local()
    received_at = received_dt.isoformat(timespec="milliseconds")
    month = received_dt.strftime("%Y%m")
    future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    item = PendingItem(content, logdata, received_at, month, future)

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
