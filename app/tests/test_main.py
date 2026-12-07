"""Tests for the notes API, run against the in-memory store (no database).

    pip install -r app/requirements.txt -r app/requirements-dev.txt
    pytest app/tests
"""

import json
import logging
import os
import sys
from pathlib import Path

import pytest

# Import the app as it runs in the container: memory store, no chaos endpoints.
os.environ.pop("PGHOST", None)
os.environ.pop("CHAOS_ENDPOINTS", None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402


@pytest.fixture
def client():
    main.store.notes.clear()
    with TestClient(main.app, raise_server_exceptions=False) as test_client:
        yield test_client


def test_health_answers_ok(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_notes_round_trip(client):
    created = client.post("/notes", json={"text": "hello"})
    assert created.status_code == 201
    listed = client.get("/notes").json()
    assert [note["text"] for note in listed["notes"]] == ["hello"]
    assert listed["storage"] == "memory"


def test_note_without_text_is_rejected(client):
    assert client.post("/notes", json={}).status_code == 422


def test_every_response_carries_a_trace_id(client):
    response = client.get("/notes", headers={"X-Amzn-Trace-Id": "Root=1-test"})
    assert response.headers["x-trace-id"] == "Root=1-test"
    assert client.get("/notes").headers["x-trace-id"].startswith("local-")


def test_unhandled_error_becomes_500_with_trace_id(client):
    response = client.get("/error")
    assert response.status_code == 500
    assert response.json()["trace_id"] == response.headers["x-trace-id"]


def test_slow_rejects_out_of_range_values(client):
    assert client.get("/slow", params={"seconds": 11}).status_code == 422


def test_crash_endpoint_is_absent_by_default(client):
    assert client.post("/crash").status_code == 404


def test_deleting_all_notes_is_impossible_by_default(client):
    client.post("/notes", json={"text": "keep me"})
    assert client.delete("/notes").status_code == 405  # the path exists, the method does not
    assert len(client.get("/notes").json()["notes"]) == 1


def test_memory_store_delete_all():
    store = main.MemoryStore()
    store.add("a")
    store.add("b")
    assert store.delete_all() == 2
    assert store.all() == []


def test_log_records_are_single_json_objects():
    formatter = main.JsonFormatter()
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        record = logging.LogRecord(
            "notes", logging.ERROR, __file__, 1, "request", None, sys.exc_info()
        )
    record.fields = {"path": "/error", "status": 500}
    line = formatter.format(record)
    assert "\n" not in line  # a traceback must not split the event
    entry = json.loads(line)
    assert entry["level"] == "ERROR"
    assert entry["path"] == "/error"
    assert "RuntimeError: boom" in entry["exception"]
