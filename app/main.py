"""A deliberately small notes API: the toy workload for every stage.

Storage is chosen at startup:

- no PGHOST in the environment -> notes live in this process's memory (stage 01);
- PGHOST set -> notes live in Postgres (stage 02 onward). psycopg reads the
  standard libpq variables PGHOST, PGPORT, PGUSER, PGPASSWORD and PGDATABASE,
  so the app needs no connection string of its own.

Every response carries `served_by` (the container's hostname), so you can see
which copy of the app answered when several run behind a load balancer.

Logs (stage 04) are one JSON object per line on stdout: ECS ships stdout to
CloudWatch Logs, where each line becomes one event whose fields can be queried.
"""

import json
import logging
import os
import socket
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

HOSTNAME = socket.gethostname()


# --- Logging (stage 04) --------------------------------------------------------


class JsonFormatter(logging.Formatter):
    """One JSON object per log record. A traceback goes into the "exception"
    field of the same object, so it stays one event instead of one per line."""

    def format(self, record):
        entry = {
            "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "served_by": HOSTNAME,
        }
        entry.update(getattr(record, "fields", {}))
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure_logging():
    """Send the app's and uvicorn's logs through the JSON formatter.

    Uvicorn sets up its own logging before it imports this module, so
    replacing its handlers here takes effect. Its per-request access log is
    switched off in the Dockerfile (`--no-access-log`); the middleware below
    writes a richer one.
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    for name in ("notes", "uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.handlers = [handler]
        logger.setLevel(level)
        logger.propagate = False


configure_logging()
log = logging.getLogger("notes")


class NoteIn(BaseModel):
    text: str


class MemoryStore:
    """Notes in a Python list: lost on restart, and not shared between copies."""

    name = "memory"

    def __init__(self):
        self.notes = []

    def setup(self):
        pass

    def close(self):
        pass

    def add(self, text):
        note = {"id": len(self.notes) + 1, "text": text}
        self.notes.append(note)
        return note

    def all(self):
        return list(self.notes)

    def delete_all(self):
        deleted = len(self.notes)
        self.notes.clear()
        return deleted


class PostgresStore:
    """Notes in a Postgres table.

    With pool_size > 0 (the default, stage 06), connections come from a pool:
    opened once and reused, so a request does not pay for a new TCP connection,
    a TLS handshake with certificate verification, and a login every time. The
    pool also caps how many connections this copy of the app can hold, which
    matters once autoscaling multiplies the copies. pool_size 0 opens a fresh
    connection per request, as stages 02 to 05 did, for comparison.
    """

    name = "postgres"

    def __init__(self, pool_size):
        self.pool_size = pool_size
        self.pool = None

    def setup(self):
        if self.pool_size > 0:
            from psycopg_pool import ConnectionPool

            self.pool = ConnectionPool(
                conninfo="",  # everything comes from the PG* environment variables
                min_size=1,
                max_size=self.pool_size,
                kwargs={"connect_timeout": 5},
                # Test each connection before handing it out: after a database
                # failover (stage 05) the pool's old connections are dead.
                check=ConnectionPool.check_connection,
                timeout=10,  # how long a request waits for a free connection
                open=True,
            )
            self.pool.wait(timeout=30)  # fail at startup if the database is unreachable
        with self._connection() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS notes (id SERIAL PRIMARY KEY, text TEXT NOT NULL)"
            )

    def close(self):
        if self.pool is not None:
            self.pool.close()

    @contextmanager
    def _connection(self):
        """A connection for one unit of work; commits on success."""
        if self.pool is not None:
            with self.pool.connection() as conn:
                yield conn
        else:
            import psycopg  # imported here so the memory store needs no database driver

            with psycopg.connect(connect_timeout=5) as conn:
                yield conn

    def add(self, text):
        with self._connection() as conn:
            row = conn.execute(
                "INSERT INTO notes (text) VALUES (%s) RETURNING id, text", (text,)
            ).fetchone()
        return {"id": row[0], "text": row[1]}

    def all(self):
        with self._connection() as conn:
            rows = conn.execute("SELECT id, text FROM notes ORDER BY id").fetchall()
        return [{"id": note_id, "text": text} for note_id, text in rows]

    def delete_all(self):
        with self._connection() as conn:
            return conn.execute("DELETE FROM notes").rowcount


def make_store():
    if os.environ.get("PGHOST"):
        return PostgresStore(pool_size=int(os.environ.get("DB_POOL_SIZE", "5")))
    return MemoryStore()


store = make_store()


@asynccontextmanager
async def lifespan(app):
    log.info(
        "starting",
        extra={"fields": {"storage": store.name, "pool_size": getattr(store, "pool_size", None)}},
    )
    store.setup()
    yield
    store.close()


app = FastAPI(title="LearningAWS notes", lifespan=lifespan)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    """One log line per request, and a trace id to find it by.

    The load balancer adds an X-Amzn-Trace-Id header to every request it
    forwards; returning it as X-Trace-Id lets a client quote it in a bug report.
    Deliberately not logged: query strings and client IPs, which can carry
    secrets or personal data.
    """
    started = time.perf_counter()
    trace_id = request.headers.get("x-amzn-trace-id") or f"local-{uuid.uuid4().hex[:16]}"
    fields = {"method": request.method, "path": request.url.path, "trace_id": trace_id}
    try:
        response = await call_next(request)
    except Exception:
        log.exception("unhandled error", extra={"fields": fields})
        response = JSONResponse({"detail": "internal error", "trace_id": trace_id}, status_code=500)
    fields["status"] = response.status_code
    fields["duration_ms"] = round((time.perf_counter() - started) * 1000, 1)
    # The load balancer polls /health on every task every few seconds; logging
    # those would bury the requests that matter.
    if request.url.path != "/health":
        level = logging.ERROR if response.status_code >= 500 else logging.INFO
        log.log(level, "request", extra={"fields": fields})
    response.headers["x-trace-id"] = trace_id
    return response


@app.get("/")
def index():
    return {"app": "LearningAWS notes", "storage": store.name, "served_by": HOSTNAME}


@app.get("/health")
def health():
    """What the load balancer polls. Kept cheap: it does not touch the database,
    so a slow database does not make every copy look dead at once."""
    return {"status": "ok", "served_by": HOSTNAME}


@app.get("/notes")
def list_notes():
    return {"notes": store.all(), "storage": store.name, "served_by": HOSTNAME}


@app.post("/notes", status_code=201)
def add_note(note: NoteIn):
    return {"note": store.add(note.text), "storage": store.name, "served_by": HOSTNAME}


@app.get("/slow")
def slow(seconds: float = Query(1.0, ge=0, le=10)):
    """Waits without using CPU, like a slow downstream call."""
    time.sleep(seconds)
    return {"slept_seconds": seconds, "served_by": HOSTNAME}


@app.get("/work")
def work(ms: int = Query(200, ge=1, le=2000)):
    """Burns CPU for about `ms` milliseconds: the load for the autoscaling stage."""
    deadline = time.perf_counter() + ms / 1000
    iterations = 0
    while time.perf_counter() < deadline:
        iterations += 1
    return {"busy_ms": ms, "iterations": iterations, "served_by": HOSTNAME}


@app.get("/error")
def error():
    """Fails on purpose: the source of 500s for the alarms in stage 04."""
    raise RuntimeError("deliberate failure for the observability experiments")


# Stage 05: an endpoint that kills this copy of the app, as a crash would.
# Anyone who can reach it can take tasks down, so it only exists when the
# CHAOS_ENDPOINTS variable is set (the stack sets it with `-c chaos=true`).
if os.environ.get("CHAOS_ENDPOINTS") == "true":

    @app.post("/crash")
    def crash():
        """Exit the process abruptly shortly after answering: no draining, no
        graceful shutdown, requests in flight on this task are cut off."""
        log.warning("crashing on request", extra={"fields": {"exit_in_seconds": 0.2}})
        threading.Timer(0.2, os._exit, args=[1]).start()
        return {"crashing": HOSTNAME}

    # Stage 08: the accident to recover from. Behind the same switch, because
    # an endpoint that deletes every note must never be reachable by default.
    @app.delete("/notes")
    def delete_all_notes():
        deleted = store.delete_all()
        log.warning("deleted all notes on request", extra={"fields": {"deleted": deleted}})
        return {"deleted": deleted, "served_by": HOSTNAME}
