"""A search waits seconds on SQL and model servers; neither the event loop nor a pooled connection may wait with it.

On 2026-12-22 and 2026-12-24 the MCP handler ran searches on the event loop. Requests that had finished could not
give their connection back until the search ended, so the pool filled and 700 requests failed.
"""
import asyncio
import threading
import types
import uuid

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import QueuePool

import app.main as main
from app import db as app_db
from app import services
from app.planner import RetrievalChannel, RetrievalPlan

ADMIN = {"username": "admin", "password": "correct-horse-battery-staple"}


def test_mcp_searches_run_side_by_side(monkeypatch):
    token = types.SimpleNamespace(id=uuid.uuid4().hex, name="t", requests_per_minute=60, max_concurrent_requests=5,
                                  query_timeout_seconds=30, allowed_tools=["search_knowledge"], allowed_knowledge_base_ids=[])
    both_searching = threading.Barrier(2, timeout=5)

    def search(*_args):
        both_searching.wait()  # breaks unless a second search starts while this one is still running
        return {"answer": "found"}

    monkeypatch.setattr(main, "bearer_token", lambda *_args: token)
    monkeypatch.setattr(main, "effective_mcp_knowledge_base_ids", lambda *_args: [])
    monkeypatch.setattr(main, "authorized_query", search)
    monkeypatch.setattr(main, "record_retrieval_execution", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main, "record_mcp_tool_audit", lambda *_args, **_kwargs: None)
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search_knowledge", "arguments": {"query": "q"}}}

    async def two_searches():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
            return await asyncio.gather(client.post("/mcp", json=call), client.post("/mcp", json=call))

    with TestClient(main.app):  # creates the schema
        replies = asyncio.run(two_searches())
    assert [reply.json().get("result", {}).get("content", [{}])[0].get("text") for reply in replies] == ["found", "found"]


def test_mcp_still_answers_a_body_that_is_not_json():
    with TestClient(main.app) as client:
        reply = client.post("/mcp", content=b"{not json")
    assert reply.status_code == 200
    assert reply.json()["error"]["code"] == "MCP_REQUEST_INVALID"


def test_no_pooled_connection_is_held_while_the_answer_is_written(monkeypatch):
    engine = create_engine(app_db.engine.url, poolclass=QueuePool, connect_args={"check_same_thread": False})
    held = []

    class AnswerModel:
        reranker_enabled = False
        llm_enabled = True
        answer_attempts = 1

        def answer_from_sources(self, query, sources):
            held.append(engine.pool.checkedout())
            return "Payroll runs on APP-07 [S1]."

    monkeypatch.setattr(services, "LLMClient", AnswerModel)
    with TestClient(main.app) as client:
        assert client.post("/api/v1/auth/login", json=ADMIN).status_code == 200
        kb = client.post("/api/v1/knowledge-bases", json={"name": "Pool", "code": f"pool-{uuid.uuid4().hex[:8]}"}).json()
        client.post(f"/api/v1/knowledge-bases/{kb['id']}/activate")
        client.post(f"/api/v1/knowledge-bases/{kb['id']}/documents", files={"file": ("pay.txt", b"Payroll runs on APP-07.", "text/plain")})
        while client.post("/api/v1/internal/process-next").json()["processed"]:
            pass
        app_db.SessionLocal.configure(bind=engine)
        try:
            reply = client.post("/api/v1/query", json={"query": "Payroll APP-07", "knowledge_base_ids": [kb["id"]]})
        finally:
            app_db.SessionLocal.configure(bind=app_db.engine)
            engine.dispose()
    assert "APP-07 [S1]" in reply.json()["answer"]
    assert held == [0]


def test_searches_beyond_the_connection_budget_wait_and_then_report_busy(monkeypatch):
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(services, "_retrieval_slots", slots)
    monkeypatch.setattr(services, "remaining_timeout", lambda _default: 0.05)
    plan = RetrievalPlan(intent="search", channels=[], rerank_enabled=False)
    with services._retrieval_slot(), pytest.raises(HTTPException) as refused:
        services.query_documents(None, "q", ["kb"], 3, plan=plan, generate_answer=False)
    assert refused.value.status_code == 503
    assert refused.value.detail["code"] == "RETRIEVAL_BUSY" and refused.value.detail["retryable"] is True
    assert slots.acquire(blocking=False), "a finished search must give its slot back"


def test_the_pool_holds_every_concurrent_retrieval_with_connections_to_spare():
    pool = app_db.engine_for("postgresql+psycopg://unused/unused", **app_db.API_POOL).pool
    capacity = pool.size() + pool._max_overflow
    assert capacity >= services.CONCURRENT_RETRIEVALS * len(RetrievalChannel) + 10
