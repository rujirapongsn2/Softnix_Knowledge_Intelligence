"""A Knowledge Base report reads its documents in batches; loading 10,000 at once took 2 GB and killed the api."""
import uuid

import pytest
from fastapi.testclient import TestClient

from app import data_quality
from app.db import SessionLocal
from app.main import app
from app.models import Document, KnowledgeBase


@pytest.fixture
def knowledge_base_id():
    with TestClient(app), SessionLocal() as db:  # TestClient creates the schema
        kb = KnowledgeBase(code=f"batch-{uuid.uuid4().hex[:8]}", name="Batches", status="active", retrieval_config={})
        db.add(kb); db.flush()
        for index in range(5):
            db.add(Document(knowledge_base_id=kb.id, original_filename=f"{index}.txt", stored_filename=f"{index}.txt",
                            storage_path=f"/missing/{index}", mime_type="text/plain", file_size=1, title=f"Doc {index}",
                            checksum_sha256=uuid.uuid4().hex * 2, document_type="general", tags=[], status="completed",
                            extracted_text="text " * (index * 30)))
        db.commit()
        yield kb.id


def _without_times(report):
    return {**{key: value for key, value in report.items() if key != "evaluated_at"},
            "documents": [{key: value for key, value in row.items() if key != "evaluated_at"} for row in report["documents"]]}


def test_batch_size_does_not_change_the_report(knowledge_base_id, monkeypatch):
    with SessionLocal() as db:
        whole = data_quality.build_knowledge_base_quality_report(db, knowledge_base_id)
        db.query(Document).filter_by(knowledge_base_id=knowledge_base_id).update({"quality_fingerprint": None, "quality_report": None})
        db.commit()
    monkeypatch.setattr(data_quality, "REPORT_BATCH_SIZE", 2)
    with SessionLocal() as db:
        batched = data_quality.build_knowledge_base_quality_report(db, knowledge_base_id)
    assert whole["document_count"] == 5
    assert _without_times(batched) == _without_times(whole)


def test_an_interrupted_report_keeps_finished_batches_and_never_holds_more_than_one(knowledge_base_id, monkeypatch):
    monkeypatch.setattr(data_quality, "REPORT_BATCH_SIZE", 2)
    build, loaded = data_quality.build_document_quality_reports, []

    def killed_on_the_third_batch(db, documents, **kwargs):
        loaded.append(sum(isinstance(row, Document) for row in db.identity_map.values()))
        if len(loaded) == 3:
            raise MemoryError
        return build(db, documents, **kwargs)

    monkeypatch.setattr(data_quality, "build_document_quality_reports", killed_on_the_third_batch)
    with SessionLocal() as db, pytest.raises(MemoryError):
        data_quality.build_knowledge_base_quality_report(db, knowledge_base_id)
    with SessionLocal() as db:
        cached = db.query(Document).filter(Document.knowledge_base_id == knowledge_base_id,
                                           Document.quality_fingerprint.is_not(None)).count()
    assert loaded == [2, 2, 1]
    assert cached == 4
