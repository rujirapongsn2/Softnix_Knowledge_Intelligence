import json

import httpx
import pytest

from app.retrieval import LightRAGRetrievalEngine, RetrievalEngineError


def test_lightrag_adapter_ingests_and_maps_citations():
    requests = []

    def handler(request: httpx.Request):
        requests.append(request)
        if request.url.path == "/documents/text":
            payload = json.loads(request.content)
            assert payload == {"text": "[softnix-kb:kb-1]\nCustomer Portal is hosted on APP-01.", "file_source": "skip/kb-1/softnix-kb=kb-1__doc=doc-1__Architecture"}
            return httpx.Response(202, json={"track_id": "track-1"})
        assert request.url.path == "/query/data", "retrieval only: LightRAG must not write an answer the platform discards"
        return httpx.Response(200, json={"status": "success", "data": {
            "entities": [], "relationships": [],
            "chunks": [
                {"reference_id": "1", "content": "Customer Portal is hosted on APP-01.", "file_path": "softnix-kb=kb-1__doc=doc-1__Architecture", "chunk_id": "c-1"},
                {"reference_id": "2", "content": "must be filtered", "file_path": "softnix-kb=other-kb__doc=other-doc__Other", "chunk_id": "c-9"},
                {"reference_id": "1", "content": "APP-01 runs in the primary data centre.", "file_path": "softnix-kb=kb-1__doc=doc-1__Architecture", "chunk_id": "c-2"},
            ],
            "references": [{"reference_id": "1", "file_path": "softnix-kb=kb-1__doc=doc-1__Architecture"},
                           {"reference_id": "2", "file_path": "softnix-kb=other-kb__doc=other-doc__Other"}],
        }, "metadata": {"query_mode": "mix"}})

    engine = LightRAGRetrievalEngine(base_url="http://lightrag.test", api_key="key", client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert engine.ingest("doc-1", "kb-1", "Customer Portal is hosted on APP-01.", "Architecture") == "track-1"
    evidence = engine.query("What is hosted on APP-01?", ["kb-1"], 10)
    assert evidence.answer is None
    assert evidence.sources[0]["citation_id"] == "S1"
    assert evidence.sources[0]["document_id"] == "doc-1"
    assert evidence.sources[0]["title"] == "Architecture"
    assert len(evidence.sources) == 1, "another Knowledge Base's reference is filtered out"
    assert evidence.sources[0]["excerpt"] == "Customer Portal is hosted on APP-01.\n\nAPP-01 runs in the primary data centre.", "a document's chunks are joined in order"
    assert requests[0].headers["X-API-Key"] == "key"


def _query_engine(payload):
    return LightRAGRetrievalEngine(base_url="http://lightrag.test", client=httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))))


def test_lightrag_adapter_fills_the_limit_after_dropping_other_knowledge_bases():
    foreign = [{"reference_id": str(i), "file_path": f"softnix-kb=other-kb__doc=other-{i}__Other"} for i in range(1, 6)]
    own = [{"reference_id": str(i), "file_path": f"softnix-kb=kb-1__doc=doc-{i}__Own {i}"} for i in range(6, 9)]
    evidence = _query_engine({"status": "success", "data": {
        "chunks": [{"reference_id": "7", "content": "own seven"}, {"content": "chunk without a reference"}],
        "references": foreign + own,
    }}).query("question", ["kb-1"], 2)
    assert [s["document_id"] for s in evidence.sources] == ["doc-6", "doc-7"], "foreign references ahead must not use up the limit"
    assert [s["citation_id"] for s in evidence.sources] == ["S1", "S2"], "citations are numbered without gaps"
    assert [s["excerpt"] for s in evidence.sources] == ["", "own seven"], "a chunk without a reference_id is not attached to anything"


def test_lightrag_adapter_reads_no_result_as_no_evidence():
    for payload in ({"status": "failure", "message": "Query returned no results", "data": {}, "metadata": {"failure_reason": "no_results"}},
                    {"status": "failure", "message": "Query returned empty dataset.", "data": {"chunks": [], "references": []}}):
        assert _query_engine(payload).query("question", ["kb-1"], 10).sources == []


def test_lightrag_adapter_raises_when_the_query_itself_failed():
    try:
        _query_engine({"status": "failure", "message": "Missing tokenizer, cannot build LLM context.", "data": {}}).query("question", ["kb-1"], 10)
    except RetrievalEngineError as exc:
        assert exc.code == "RETRIEVAL_ENGINE_REJECTED"
        assert "Missing tokenizer" in exc.detail
    else:
        raise AssertionError("a failed LightRAG query must not read as an empty result")


def test_lightrag_adapter_reads_processing_track_status():
    def handler(request: httpx.Request):
        assert request.url.path == "/documents/track_status/track-1"
        return httpx.Response(200, json={"documents": [{"status": "PROCESSED"}]})

    engine = LightRAGRetrievalEngine(base_url="http://lightrag.test", client=httpx.Client(transport=httpx.MockTransport(handler)))
    track = engine.track_status("track-1")
    assert track["status"] == "processed"
    assert track["error"] is None


SOURCE_EXISTS = {"detail": "Document storage already contains 'softnix-kb=kb-1__doc=doc-1__Architecture' (Status: processed)."}


def _paged(rows, page_size=2):
    """Answer POST /documents/paginated like LightRAG: one page of ``page_size`` rows at a time."""
    def respond(request: httpx.Request):
        page = json.loads(request.content)["page"]
        chunk = rows[(page - 1) * page_size:page * page_size]
        return httpx.Response(200, json={"documents": chunk, "pagination": {"page": page, "has_next": page * page_size < len(rows)}})
    return respond


def _other(n):
    return {"id": f"remote-other-{n}", "status": "processed", "file_path": f"softnix-kb=kb-1__doc=other-{n}__Other"}


def test_lightrag_adapter_replaces_failed_source_before_retrying():
    calls = []
    failed = {"id": "remote-1", "status": "failed", "file_path": "softnix-kb=kb-1__doc=doc-1__Architecture"}

    def handler(request: httpx.Request):
        calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/documents/text":
            if calls.count(("POST", "/documents/text")) == 1:
                return httpx.Response(409, json=SOURCE_EXISTS)
            return httpx.Response(202, json={"track_id": "track-2"})
        if request.url.path == "/documents/paginated":
            # The source disappears after the delete request.
            return _paged([] if ("DELETE", "/documents/delete_document") in calls else [failed])(request)
        if request.method == "DELETE" and request.url.path == "/documents/delete_document":
            return httpx.Response(200, json={"status": "deletion_started"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    engine = LightRAGRetrievalEngine(base_url="http://lightrag.test", client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert engine.ingest("doc-1", "kb-1", "evidence", "Architecture") == "track-2"
    assert calls == [
        ("POST", "/documents/text"), ("POST", "/documents/paginated"),
        ("DELETE", "/documents/delete_document"), ("POST", "/documents/paginated"),
        ("POST", "/documents/text"),
    ]


def test_lightrag_adapter_reuses_processed_source_beyond_the_first_page():
    # GET /documents stops at 1000 sources; a document listed after them must still be found and reused.
    processed = {"id": "remote-1", "status": "processed", "track_id": "track-existing",
                 "file_path": "softnix-kb=kb-1__doc=doc-1__Architecture"}
    listing = _paged([_other(1), _other(2), _other(3), _other(4), processed])
    pages = []

    def handler(request: httpx.Request):
        if request.method == "POST" and request.url.path == "/documents/text":
            return httpx.Response(409, json=SOURCE_EXISTS)
        if request.url.path == "/documents/paginated":
            pages.append(json.loads(request.content)["page"])
            return listing(request)
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    engine = LightRAGRetrievalEngine(base_url="http://lightrag.test", client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert engine.ingest("doc-1", "kb-1", "evidence", "Architecture") == "track-existing"
    assert pages == [1, 2, 3]


def test_lightrag_adapter_delete_waits_until_the_source_leaves_every_page():
    target = {"id": "remote-1", "status": "processed", "file_path": "softnix-kb=kb-1__doc=doc-1__Architecture"}
    listings = []

    def handler(request: httpx.Request):
        if request.url.path == "/documents/delete_document":
            return httpx.Response(200, json={"status": "deletion_started"})
        if request.url.path == "/documents/paginated":
            if json.loads(request.content)["page"] == 1:
                listings.append(1)
            # Still listed on the second page at the first look, gone at the second.
            return _paged([_other(1), _other(2)] + ([target] if len(listings) == 1 else []))(request)
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    engine = LightRAGRetrievalEngine(base_url="http://lightrag.test", client=httpx.Client(transport=httpx.MockTransport(handler)))
    engine.delete_remote_document("remote-1")
    assert len(listings) == 2


def test_lightrag_adapter_keeps_a_busy_pipeline_apart_from_an_existing_source():
    def handler(request: httpx.Request):
        if request.url.path == "/documents/text":
            return httpx.Response(409, json={"detail": "Pipeline is busy"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    engine = LightRAGRetrievalEngine(base_url="http://lightrag.test", client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(RetrievalEngineError, match="RETRIEVAL_ENGINE_BUSY"):
        engine.ingest("doc-1", "kb-1", "evidence", "Architecture")


def test_lightrag_adapter_reports_an_existing_source_it_cannot_list():
    def handler(request: httpx.Request):
        if request.url.path == "/documents/text":
            return httpx.Response(409, json=SOURCE_EXISTS)
        if request.url.path == "/documents/paginated":
            return _paged([_other(1)])(request)
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    engine = LightRAGRetrievalEngine(base_url="http://lightrag.test", client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(RetrievalEngineError, match="RETRIEVAL_ENGINE_SOURCE_EXISTS"):
        engine.ingest("doc-1", "kb-1", "evidence", "Architecture")


def test_lightrag_adapter_requires_single_workspace():
    engine = LightRAGRetrievalEngine(base_url="http://lightrag.test", client=httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))))
    try:
        engine.query("question", ["kb-1", "kb-2"], 10)
    except RuntimeError as exc:
        assert str(exc) == "MULTI_KNOWLEDGE_BASE_ENGINE_QUERY_UNSUPPORTED"
    else:
        raise AssertionError("Expected a workspace-scope validation error")


def test_namespace_removed_from_every_chunk_before_passage_selection():
    evidence = _query_engine({"status": "success", "data": {
        "chunks": [{"reference_id": "1", "content": "[softnix-kb:kb-1]\nFirst"},
                   {"reference_id": "1", "content": "[softnix-kb:kb-1]\nSecond"}],
        "references": [{"reference_id": "1", "file_path": "softnix-kb=kb-1__doc=doc-1__Own"}],
    }}).query("question", ["kb-1"], 5)
    assert evidence.sources[0]["excerpt"] == "First\n\nSecond"
