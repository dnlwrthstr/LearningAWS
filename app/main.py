"""A deliberately small notes API: the toy workload for every stage.

Storage is chosen at startup:

- no PGHOST in the environment -> notes live in this process's memory (stage 01);
- PGHOST set -> notes live in Postgres (stage 02 onward). psycopg reads the
  standard libpq variables PGHOST, PGPORT, PGUSER, PGPASSWORD and PGDATABASE,
  so the app needs no connection string of its own.

Every response carries `served_by` (the container's hostname), so you can see
which copy of the app answered when several run behind a load balancer.
"""

import os
import socket
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query
from pydantic import BaseModel

HOSTNAME = socket.gethostname()


class NoteIn(BaseModel):
    text: str


class MemoryStore:
    """Notes in a Python list: lost on restart, and not shared between copies."""

    name = "memory"

    def __init__(self):
        self.notes = []

    def setup(self):
        pass

    def add(self, text):
        note = {"id": len(self.notes) + 1, "text": text}
        self.notes.append(note)
        return note

    def all(self):
        return list(self.notes)


class PostgresStore:
    """Notes in a Postgres table. One connection per request keeps it simple;
    connection pooling is a later lesson."""

    name = "postgres"

    def _connect(self):
        import psycopg  # imported here so the memory store needs no database driver

        return psycopg.connect(connect_timeout=5)

    def setup(self):
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS notes (id SERIAL PRIMARY KEY, text TEXT NOT NULL)"
            )

    def add(self, text):
        with self._connect() as conn:
            row = conn.execute(
                "INSERT INTO notes (text) VALUES (%s) RETURNING id, text", (text,)
            ).fetchone()
        return {"id": row[0], "text": row[1]}

    def all(self):
        with self._connect() as conn:
            rows = conn.execute("SELECT id, text FROM notes ORDER BY id").fetchall()
        return [{"id": note_id, "text": text} for note_id, text in rows]


def make_store():
    if os.environ.get("PGHOST"):
        return PostgresStore()
    return MemoryStore()


store = make_store()


@asynccontextmanager
async def lifespan(app):
    store.setup()
    yield


app = FastAPI(title="LearningAWS notes", lifespan=lifespan)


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
