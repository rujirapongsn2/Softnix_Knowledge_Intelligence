import os
import tempfile

_TEST_ROOT = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_ROOT}/skip.db"
os.environ["FILE_STORAGE_PATH"] = f"{_TEST_ROOT}/files"
os.environ["INITIAL_ADMIN_PASSWORD"] = "correct-horse-battery-staple"
os.environ["LIGHTRAG_BASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["LLM_API_KEY"] = ""
os.environ["EXT_OCR_KEY"] = ""
os.environ["APP_ENV"] = "test"

from fastapi.testclient import TestClient

from app.main import app
from app.models import AuditLog, Document, User

ADMIN = {"username": "admin", "password": "correct-horse-battery-staple"}


def client():
    with TestClient(app) as test_client:
        assert test_client.post("/api/v1/auth/login", json=ADMIN).status_code == 200
        yield test_client


import pytest


@pytest.fixture(autouse=True)
def _fresh_db():
    """Each test gets a clean database (tests share one process-wide SQLite)."""
    from app.db import Base, engine, SessionLocal

    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        settings = __import__("app.config", fromlist=["get_settings"]).get_settings()
        db.add(
            User(
                username=settings.initial_admin_username,
                password_hash=__import__("app.security", fromlist=["password_hash"]).password_hash(
                    settings.initial_admin_password
                ),
                role="admin",
            )
        )
        db.commit()
    yield
    Base.metadata.drop_all(engine)


from datetime import datetime
from pathlib import Path
import hashlib

from app.config import get_settings
from app.db import SessionLocal
from app.models import (
    DocumentChunk,
    DocumentMetadataTemplate,
    DocumentMetadataValue,
    Entity,
    EntitySource,
    KnowledgeBase,
    LegalInstrument,
)
from app.services import process_next_job, embedding_signature


@pytest.fixture
def sample():
    for tc in client():
        tc.headers["Idempotency-Key"] = "test-copy"
        source = tc.post("/api/v1/knowledge-bases", json={"name": "Land Law", "icon": "legal"}).json()["id"]
        folder = get_settings().file_root / source
        folder.mkdir(parents=True, exist_ok=True)
        fields = [{"key": "issuer", "field_type": "text", "filterable": True}]
        with SessionLocal() as db:
            template = DocumentMetadataTemplate(
                knowledge_base_id=source, code="land", name="Land", fields=fields, version=3
            )
            db.add(template)
            db.flush()
            kb = db.get(KnowledgeBase, source)
            kb.cover_image_path = f"{source}/cover.png"
            (folder / "cover.png").write_bytes(b"cover")
            for name in ["a", "b", "deleted", "failed"]:
                path = folder / name
                path.write_text(name)
                ref = folder / (name + ".pdf")
                ref.write_bytes(b"reference")
                doc = Document(
                    knowledge_base_id=source,
                    storage_path=str(path),
                    original_filename=name,
                    stored_filename=name,
                    mime_type="text/markdown",
                    file_size=1,
                    reference_file_path=str(ref),
                    reference_file_size=9,
                    reference_file_filename=ref.name,
                    metadata_template_id=template.id,
                    metadata_template_fields=fields,
                    metadata_template_version=3,
                    document_metadata={"issuer": name},
                    extracted_text=name,
                    external_id=name,
                    checksum_sha256=hashlib.sha256(name.encode()).hexdigest(),
                    status="failed" if name == "failed" else "completed",
                    error_code="RETRIEVAL_ENGINE_UNAVAILABLE" if name == "failed" else None,
                    deleted_at=datetime.utcnow() if name == "deleted" else None,
                )
                db.add(doc)
                db.flush()
                node = Entity(
                    knowledge_base_id=source,
                    name=name,
                    canonical_name=name,
                    identity_key="legal:" + doc.id,
                    source_count=1,
                    origin="legal_schema",
                    attributes={"document_id": doc.id},
                )
                db.add(node)
                db.flush()
                db.add(EntitySource(entity_id=node.id, document_id=doc.id, excerpt=name))
                db.add(LegalInstrument(knowledge_base_id=source, document_id=doc.id, status_source="manual"))
            db.commit()
        yield tc, "/api/v1/knowledge-bases/" + source, folder


def work():
    with SessionLocal() as db:
        assert process_next_job(db)


def test_structure(sample):
    tc, url, folder = sample
    result = tc.post(url + "/duplicate", json={"name": "test"}).json()
    assert result["status"] == "completed"
    target = result["target_id"]
    with SessionLocal() as db:
        kb = db.get(KnowledgeBase, target)
        assert kb.status == "draft" and kb.owner_user_ids and kb.icon == "legal"
        assert (get_settings().file_root / kb.cover_image_path).read_bytes() == b"cover"
        assert db.query(DocumentMetadataTemplate).filter_by(knowledge_base_id=target).one().version == 3
        assert not db.query(Document).filter_by(knowledge_base_id=target).count()
    assert tc.post(url + "/duplicate", json={"name": "  "}).status_code == 422


def test_full_retry(sample):
    tc, url, folder = sample
    body = {"name": "Copy", "mode": "full_copy"}
    preview = tc.post(url + "/duplicate-preview", json={"mode": "full_copy"}).json()
    assert preview["documents"] == 2 and preview["bytes"] == 20
    (folder / "a").unlink()
    result = tc.post(url + "/duplicate", json=body).json()
    target = result["target_id"]
    status = "/api/v1/duplication-jobs/" + result["id"]
    work()
    first = tc.get(status).json()
    assert first["failed"] == first["completed"] == 1, first
    assert first["errors"][0]["error"] == "FILE_NOT_FOUND"
    with SessionLocal() as db:
        assert db.get(KnowledgeBase, target).deleted_at
        original = db.query(Document).filter_by(knowledge_base_id=target).one().id
    (folder / "a").write_text("a")
    assert tc.post(status + "/retry").is_success
    work()
    assert tc.get(status).json()["status"] == "completed"
    assert tc.post(status + "/cancel").status_code == 409
    with SessionLocal() as db:
        assert db.get(KnowledgeBase, target).deleted_at is None
        docs = db.query(Document).filter_by(knowledge_base_id=target).all()
        assert len(docs) == 2 and original in {d.id for d in docs}
        for d in docs:
            assert Path(d.reference_file_path).read_bytes() == b"reference"
            assert Path(d.storage_path).parent.name == target and not d.external_id
            assert db.get(DocumentMetadataTemplate, d.metadata_template_id).knowledge_base_id == target
            assert (
                db.query(DocumentMetadataValue).filter_by(document_id=d.id).one().value_text
                == d.original_filename
            )
            assert db.query(DocumentChunk).filter_by(document_id=d.id).one().content == d.extracted_text
            assert db.query(LegalInstrument).filter_by(document_id=d.id).one().status_source == "manual"
            node = db.get(Entity, db.query(EntitySource).filter_by(document_id=d.id).one().entity_id)
            assert node.knowledge_base_id == target and node.attributes["document_id"] == d.id


def test_cancel(sample):
    tc, url, folder = sample
    result = tc.post(url + "/duplicate", json={"name": "Copy", "mode": "full_copy"}).json()
    status = "/api/v1/duplication-jobs/" + result["id"]
    (folder / "a").write_text("bad")
    work()
    assert tc.get(status).json()["failed"] == 1
    assert tc.post(status + "/cancel").is_success
    work()
    assert tc.get(status).json()["status"] == "cancelled"
    assert not (folder.parent / result["target_id"]).exists()
    assert (folder / "b").read_text() == "b"


def test_copy_options_and_access(sample):
    tc, url, folder = sample
    body = {
        "name": "Copy",
        "mode": "full_copy",
        "options": {
            "include_failed_documents": True,
            "copy_cover": False,
            "copy_reference_files": False,
            "preserve_manual_metadata": False,
            "copy_document_templates": False,
        },
    }
    result = tc.post(url + "/duplicate", json=body).json()
    assert result["total"] == 3
    assert tc.post(url + "/duplicate", json={**body, "mode": "reprocess"}).status_code == 422
    assert result["target_id"] not in {kb["id"] for kb in tc.get("/api/v1/knowledge-bases").json()}
    work()
    with SessionLocal() as db:
        target = db.get(KnowledgeBase, result["target_id"])
        assert not target.deleted_at and not target.cover_image_path
        docs = db.query(Document).filter_by(knowledge_base_id=target.id).all()
        failed = next(d for d in docs if d.status == "failed")
        assert failed.error_code == "SOURCE_DOCUMENT_FAILED"
        assert failed.error_message == "RETRIEVAL_ENGINE_UNAVAILABLE"
        assert sorted(d.status for d in docs) == ["completed", "completed", "failed"]
        assert all(
            not d.reference_file_path
            and not d.document_metadata
            and d.metadata_template_id
            and not db.get(DocumentMetadataTemplate, d.metadata_template_id).is_active
            for d in docs
        )
        assert not db.query(DocumentMetadataValue).filter_by(knowledge_base_id=target.id).count()
        assert (
            db.query(AuditLog)
            .filter_by(target_id=target.id, action="knowledge_base.duplicate.completed")
            .count()
            == 1
        )
        db.add(User(username="reader", password_hash=db.query(User).first().password_hash, role="user"))
        db.commit()
    assert tc.post("/api/v1/auth/login", json={**ADMIN, "username": "reader"}).is_success
    assert tc.post(url + "/duplicate-preview", json={}).status_code == 403
    assert tc.post(url + "/duplicate", json=body).status_code == 403
    assert tc.get("/api/v1/duplication-jobs/" + result["id"]).status_code == 404


def test_chunk_citations_and_model_compatibility(sample, monkeypatch):
    from app import services

    tc, url, folder = sample
    with SessionLocal() as db:
        for name in ("a", "b"):
            doc = db.query(Document).filter_by(original_filename=name).one()
            services.replace_document_chunks(db, doc, name)
            chunk = db.query(DocumentChunk).filter_by(document_id=doc.id).one()
            chunk.embedding = [0.1] * get_settings().embedding_dimension
            doc.embedding_signature = embedding_signature() if name == "a" else None
            node = db.query(Entity).filter_by(name=name).one()
            node.attributes = {**node.attributes, "chunk_ids": [chunk.id]}
        db.commit()
    calls = []

    def embed(db, key):
        calls.append(db.get(Document, key).original_filename)
        db.query(DocumentChunk).filter_by(document_id=key).one().embedding = [
            0.2
        ] * get_settings().embedding_dimension
        db.get(Document, key).embedding_signature = embedding_signature()

    monkeypatch.setattr(services, "embed_document_chunks", embed)
    target = tc.post(url + "/duplicate", json={"name": "Copy", "mode": "full_copy"}).json()["target_id"]
    work()
    assert calls == ["b"]
    with SessionLocal() as db:
        doc = db.query(Document).filter_by(knowledge_base_id=target, original_filename="a").one()
        chunk = db.query(DocumentChunk).filter_by(document_id=doc.id).one()
        assert chunk.embedding and doc.embedding_signature == embedding_signature()
        node = db.query(Entity).filter_by(knowledge_base_id=target, name="a").one()
        assert node.attributes["chunk_ids"] == [chunk.id]


def test_restart_and_remote_cleanup(sample, monkeypatch):
    from app import duplication, services

    tc, url, folder = sample
    remote = set()

    class Engine:
        enabled = True

        def list_remote_documents(self):
            return [
                {
                    "knowledge_base_id": kb,
                    "document_id": doc,
                    "id": (kb, doc),
                    "status": "processing" if getattr(self, "busy", False) else "processed",
                }
                for kb, doc in remote
            ]

        def delete_remote_documents(self, keys):
            remote.difference_update(keys)

    def interrupt(db, engine, doc, text, job):
        remote.add((doc.knowledge_base_id, doc.id))
        raise SystemExit

    monkeypatch.setattr(duplication, "LightRAGRetrievalEngine", Engine)
    monkeypatch.setattr(services, "index_in_engine", interrupt)
    result = tc.post(url + "/duplicate", json={"name": "Copy", "mode": "full_copy"}).json()
    status = "/api/v1/duplication-jobs/" + result["id"]
    with pytest.raises(SystemExit):
        work()
    assert tc.get(status).json()["status"] == "queued"
    assert len(remote) == 1 and next(iter(remote))[0] == result["target_id"]
    assert tc.post(status + "/cancel").is_success
    work()
    assert not remote
    assert tc.get(status).json()["status"] == "cancelled"


def test_repeat_request_and_changed_payload(sample):
    tc, url, _ = sample
    body = {"name": "Copy", "mode": "full_copy"}
    first = tc.post(url + "/duplicate", json=body).json()
    assert tc.post(url + "/duplicate", json=body).json()["id"] == first["id"]
    assert tc.post(url + "/duplicate", json={**body, "name": "different"}).status_code == 409
    assert len(tc.get("/api/v1/duplication-jobs").json()) == 1
    del tc.headers["Idempotency-Key"]
    assert tc.post(url + "/duplicate", json=body).status_code == 422


def test_batch_mutation_and_recovery(sample, monkeypatch):
    from app import duplication

    tc, url, folder = sample
    monkeypatch.setattr(duplication, "BATCH_SIZE", 1)
    job = tc.post(url + "/duplicate", json={"name": "Copy", "mode": "full_copy"}).json()
    status = "/api/v1/duplication-jobs/" + job["id"]
    work()
    assert tc.get(status).json()["status"] == "queued"
    with SessionLocal() as db:
        first = db.query(Document).filter_by(knowledge_base_id=job["target_id"]).one()
        source = (
            db.query(Document)
            .filter_by(knowledge_base_id=folder.name, original_filename=first.original_filename)
            .one()
        )
        source.legal_metadata = {"instrument": {"official_title": "new"}}
        db.query(LegalInstrument).filter_by(document_id=source.id).one().official_title = "new"
        db.commit()
        target = first.id
    work()
    data = tc.get(status).json()
    assert data["error"] == "SOURCE_CHANGED" and data["failed"] == 1
    assert tc.post(status + "/retry").is_success
    work()
    assert tc.get(status).json()["status"] == "completed"
    with SessionLocal() as db:
        assert db.get(Document, target).legal_metadata["instrument"]["official_title"] == "new"
        assert db.query(LegalInstrument).filter_by(document_id=target).one().official_title == "new"


def test_vector_missing_and_pagination(sample, monkeypatch):
    from app import services

    tc, url, folder = sample
    with SessionLocal() as db:
        doc = db.query(Document).filter_by(original_filename="a").one()
        services.replace_document_chunks(db, doc, "a")
        db.query(DocumentChunk).one().embedding = [0.1] * get_settings().embedding_dimension
        db.commit()
    monkeypatch.setattr(services.EmbeddingClient, "enabled", property(lambda self: False))
    estimate = tc.post(url + "/duplicate-preview", json={"mode": "full_copy"}).json()
    assert estimate["rebuild"] == 1 and estimate["reusable"] == 0 and estimate["ocr"] == 0
    job = tc.post(url + "/duplicate", json={"name": "Copy", "mode": "full_copy"}).json()
    status = "/api/v1/duplication-jobs/" + job["id"]
    work()
    data = tc.get(status).json()
    assert data["status"] == "failed" and data["errors"][0]["error"] == "EMBEDDING_INCOMPLETE"
    with SessionLocal() as db:
        assert db.get(KnowledgeBase, job["target_id"]).deleted_at
    assert tc.get(status + "?offset=1&limit=1").json()["errors"] == []
    assert tc.get(status + "?limit=1").json()["errors"][0]["filename"] == "a"


def test_busy_cleanup_requeues(sample, monkeypatch):
    from app import duplication, services
    from app.models import ProcessingJob

    tc, url, folder = sample
    remote = set()

    class Engine:
        enabled = True
        busy = True

        def list_remote_documents(self):
            return [
                {
                    "knowledge_base_id": kb,
                    "document_id": doc,
                    "id": (kb, doc),
                    "status": "processing" if getattr(self, "busy", False) else "processed",
                }
                for kb, doc in remote
            ]

        def delete_remote_documents(self, keys):
            remote.difference_update(keys)

    def stop(db, engine, doc, text, job):
        remote.add((doc.knowledge_base_id, doc.id))
        raise SystemExit

    monkeypatch.setattr(duplication, "LightRAGRetrievalEngine", Engine)
    monkeypatch.setattr(services, "index_in_engine", stop)
    job = tc.post(url + "/duplicate", json={"name": "Copy", "mode": "full_copy"}).json()
    status = "/api/v1/duplication-jobs/" + job["id"]
    with pytest.raises(SystemExit):
        work()
    tc.post(status + "/cancel")
    work()
    data = tc.get(status).json()
    assert data["status"] == "queued" and data["error"] == "RETRIEVAL_ENGINE_BUSY" and remote
    Engine.busy = False
    with SessionLocal() as db:
        db.get(ProcessingJob, job["id"]).next_attempt_at = datetime.utcnow()
        db.commit()
    work()
    assert tc.get(status).json()["status"] == "cancelled" and not remote


def test_revoked_owner_can_cancel_but_cannot_read_failed_file(sample):
    from app.models import KbOwner

    tc, url, folder = sample
    with SessionLocal() as db:
        db.query(User).one().role = "user"
        db.commit()
    (folder / "a").unlink()
    result = tc.post(url + "/duplicate", json={"mode": "full_copy", "name": "Copy"}).json()
    work()
    status = "/api/v1/duplication-jobs/" + result["id"]
    assert tc.get(status).json()["errors"][0]["filename"] == "a"
    with SessionLocal() as db:
        db.query(KbOwner).filter_by(kb_id=folder.name).delete()
        db.get(KnowledgeBase, folder.name).status = "disabled"
        db.query(Document).filter_by(
            knowledge_base_id=folder.name, original_filename="a"
        ).one().title = "private"
        db.commit()
    assert tc.get(url + "/documents").status_code == 404
    for row in (
        tc.get(status).json(),
        tc.get("/api/v1/duplication-jobs").json()[0],
        tc.get("/api/v1/duplication-jobs/by-request").json(),
    ):
        assert row["source_access"] is False and row["errors"] == []
    assert tc.post(status + "/retry").status_code == 404
    assert tc.post(status + "/cancel").is_success
    work()
    assert tc.get(status).json()["status"] == "cancelled"


def test_cache_refresh_between_batches(sample, monkeypatch):
    from app import duplication

    tc, url, folder = sample
    monkeypatch.setattr(duplication, "BATCH_SIZE", 1)
    result = tc.post(url + "/duplicate", json={"mode": "full_copy", "name": "Copy"}).json()
    work()
    assert tc.get(url + "/quality-readiness").status_code == 200
    with SessionLocal() as db:
        assert (
            db.query(Document)
            .filter_by(knowledge_base_id=folder.name, original_filename="a")
            .one()
            .quality_report
        )
    work()
    assert tc.get("/api/v1/duplication-jobs/" + result["id"]).json()["status"] == "completed"


def test_quoted_uuid_is_literal_but_graph_ids_change(sample):
    tc, url, folder = sample
    with SessionLocal() as db:
        original = db.query(Document).filter_by(original_filename="a").one()
        text = "Reference " + original.id
        original.extracted_text = text
        original.legal_metadata = {"provisions": [{"evidence_quote": text}]}
        original.document_metadata = {"issuer": original.id}
        original.title = text
        entity = db.query(Entity).filter_by(name="a").one()
        entity.attributes = {"document_id": original.id, "evidence_quote": text}
        db.commit()
    job = tc.post(url + "/duplicate", json={"name": "Copy", "mode": "full_copy"}).json()
    work()
    with SessionLocal() as db:
        d = db.query(Document).filter_by(knowledge_base_id=job["target_id"], original_filename="a").one()
        assert d.title == d.extracted_text == d.legal_metadata["provisions"][0]["evidence_quote"] == text
        assert d.document_metadata["issuer"] == original.id
        entity = db.query(Entity).filter_by(knowledge_base_id=job["target_id"], name="a").one()
        assert entity.attributes == {"document_id": d.id, "evidence_quote": text}


def test_remote_cleanup_filters_and_batches(monkeypatch):
    from app import duplication
    from app.retrieval import LightRAGRetrievalEngine

    engine = LightRAGRetrievalEngine(base_url="http://test.invalid")
    scans = []
    requests = []

    def registry():
        scans.append(True)
        rows = [dict(id="foreign", knowledge_base_id="other", document_id="a")]
        if not requests:
            rows.extend(dict(id="remote-" + doc, knowledge_base_id="copy", document_id=doc) for doc in "abc")
        return rows

    def request(method, path, json):
        requests.append((method, path, json["doc_ids"]))
        return {}

    monkeypatch.setattr(engine, "list_remote_documents", registry)
    monkeypatch.setattr(engine, "_request", request)
    duplication._purge(engine, "copy", {"a", "b"})
    assert requests == [("DELETE", "/documents/delete_document", ["remote-a", "remote-b"])]
    assert len(scans) == 2


@pytest.fixture
def append_target(sample):
    tc, _, _ = sample
    dest = tc.post("/api/v1/knowledge-bases", json={"name": "Existing"}).json()["id"]
    with SessionLocal() as db:
        kb = db.get(KnowledgeBase, dest)
        kb.status = "active"
        kb.retrieval_config = {"keep": True}
        root = get_settings().file_root / dest
        root.mkdir(parents=True)
        path = root / "original"
        path.write_bytes(b"a")
        db.add(
            Document(
                knowledge_base_id=dest,
                original_filename="renamed.md",
                stored_filename="original",
                storage_path=str(path),
                file_size=1,
                mime_type="text/markdown",
                checksum_sha256=hashlib.sha256(b"a").hexdigest(),
                status="completed",
            )
        )
        db.add(DocumentMetadataTemplate(knowledge_base_id=dest, code="land", name="Existing", fields=[]))
        db.commit()
    payload = {"mode": "append", "target_id": dest}
    preview = tc.post(sample[1] + "/duplicate-preview", json=payload).json()
    return {**payload, "preview_token": preview["preview_token"]}


def test_append_existing(sample, append_target):
    tc, url, _ = sample
    dest = append_target["target_id"]
    preview = tc.post(url + "/duplicate-preview", json={"mode": "append", "target_id": dest}).json()
    assert preview["duplicates"] == preview["documents"] == 1
    result = tc.post(url + "/duplicate", json=append_target).json()
    assert result["target_id"] == dest and result["total"] == 2 and result["skipped"] == 1
    work()
    status = tc.get("/api/v1/duplication-jobs/" + result["id"]).json()
    assert status["status"] == "completed", status
    assert tc.post(url + "/duplicate", json=append_target).json()["id"] == result["id"]
    tc.headers["Idempotency-Key"] = "repeat"
    assert tc.post(url + "/duplicate", json=append_target).status_code == 409
    with SessionLocal() as db:
        kb = db.get(KnowledgeBase, dest)
        assert kb.name == "Existing" and kb.status == "active" and kb.retrieval_config == {"keep": True}
        assert not kb.cover_image_path and db.query(KnowledgeBase).filter_by(deleted_at=None).count() == 2
        docs = db.query(Document).filter_by(knowledge_base_id=dest)
        assert docs.count() == 2
        doc = docs.filter_by(original_filename="b").one()
        assert Path(doc.storage_path).read_bytes() == b"b"
        assert Path(doc.reference_file_path).read_bytes() == b"reference"
        assert doc.document_metadata == {"issuer": "b"}
        assert db.query(DocumentChunk).filter_by(document_id=doc.id).one().knowledge_base_id == dest
        assert db.query(LegalInstrument).filter_by(document_id=doc.id).one().knowledge_base_id == dest
        assert db.query(Entity).filter_by(knowledge_base_id=dest).one().attributes["document_id"] == doc.id
        assert not db.get(DocumentMetadataTemplate, doc.metadata_template_id).is_active
        assert (
            db.query(DocumentMetadataTemplate).filter_by(knowledge_base_id=dest, code="land").one().name
            == "Existing"
        )


def test_append_permissions(sample, append_target):
    from app.models import KbOwner

    tc, url, folder = sample
    for endpoint in ("/duplicate-preview", "/duplicate"):
        assert tc.post(url + endpoint, json={"mode": "append"}).status_code == 422
        assert tc.post(url + endpoint, json={"mode": "append", "target_id": folder.name}).status_code == 409
    result = tc.post(url + "/duplicate", json=append_target).json()
    with SessionLocal() as db:
        db.query(User).one().role = "user"
        db.query(KbOwner).filter_by(kb_id=append_target["target_id"]).delete()
        db.commit()
    tc.headers["Idempotency-Key"] = "denied"
    for endpoint in ("/duplicate-preview", "/duplicate"):
        assert (
            tc.post(
                url + endpoint, json={k: v for k, v in append_target.items() if k != "preview_token"}
            ).status_code
            == 403
        )
    work()
    status = "/api/v1/duplication-jobs/" + result["id"]
    assert tc.get(status).json()["status"] == "failed"
    assert tc.post(status + "/retry").status_code == 403
    assert tc.post(status + "/cancel").is_success
    work()
    assert tc.get(status).json()["status"] == "cancelled"


def test_append_cancel_remote(sample, append_target, monkeypatch):
    from app import duplication, services

    tc, url, _ = sample
    dest = append_target["target_id"]
    remote = {"existing"}

    class Engine:
        enabled = True

        def list_remote_documents(self):
            return [dict(knowledge_base_id=dest, document_id=i, id=i) for i in remote]

        def delete_remote_documents(self, keys):
            remote.difference_update(keys)

    def interrupt(db, engine, doc, text, job):
        assert doc.knowledge_base_id == dest
        remote.add(doc.id)
        raise SystemExit

    monkeypatch.setattr(duplication, "LightRAGRetrievalEngine", Engine)
    monkeypatch.setattr(services, "index_in_engine", interrupt)
    result = tc.post(url + "/duplicate", json=append_target).json()
    with pytest.raises(SystemExit):
        work()
    assert len(remote) == 2
    assert tc.post("/api/v1/duplication-jobs/" + result["id"] + "/cancel").is_success
    work()
    assert remote == {"existing"}
    with SessionLocal() as db:
        doc = db.query(Document).filter_by(knowledge_base_id=dest).one()
        assert Path(doc.storage_path).read_bytes() == b"a"
        assert db.get(KnowledgeBase, dest).status == "active"


def test_append_conflict_after_submit(sample, append_target):
    tc, url, _ = sample
    dest = append_target["target_id"]
    result = tc.post(url + "/duplicate", json=append_target).json()
    with SessionLocal() as db:
        db.add(
            Document(
                knowledge_base_id=dest,
                original_filename="later",
                stored_filename="later",
                storage_path="later",
                file_size=1,
                mime_type="text/markdown",
                checksum_sha256=hashlib.sha256(b"b").hexdigest(),
                status="completed",
            )
        )
        db.commit()
    work()
    status = "/api/v1/duplication-jobs/" + result["id"]
    data = tc.get(status).json()
    assert data["status"] == "completed" and data["skipped"] == 2 and data["completed"] == 0
    with SessionLocal() as db:
        assert {d.original_filename for d in db.query(Document).filter_by(knowledge_base_id=dest)} == {
            "later",
            "renamed.md",
        }


def test_append_shared_graph_and_template(sample, append_target):
    tc, url, folder = sample
    dest = append_target["target_id"]
    with SessionLocal() as db:
        template = db.query(DocumentMetadataTemplate).filter_by(knowledge_base_id=dest).one()
        template.name, template.version = "Land", 3
        template.fields = (
            db.query(DocumentMetadataTemplate).filter_by(knowledge_base_id=folder.name).one().fields
        )
        template_id = template.id
        db.query(Entity).filter_by(knowledge_base_id=folder.name, name="b").one().identity_key = "shared"
        db.add(
            Entity(knowledge_base_id=dest, identity_key="shared", name="original", canonical_name="original")
        )
        db.commit()
    result = tc.post(url + "/duplicate", json=append_target).json()
    work()
    assert tc.get("/api/v1/duplication-jobs/" + result["id"]).json()["status"] == "completed"
    with SessionLocal() as db:
        entity = db.query(Entity).filter_by(knowledge_base_id=dest).one()
        assert entity.name == "original" and entity.source_count == 1
        doc = db.get(Document, db.query(EntitySource).filter_by(entity_id=entity.id).one().document_id)
        assert doc.knowledge_base_id == dest and doc.metadata_template_id == template_id
        assert db.query(DocumentMetadataTemplate).filter_by(knowledge_base_id=dest).count() == 1


def test_lightrag_rejects_staged_append(sample, append_target, monkeypatch):
    from app import duplication, services
    from app.retrieval import RetrievalEvidence

    tc, url, _ = sample
    dest = append_target["target_id"]

    class Engine:
        enabled = True

        def query(self, *args):
            return RetrievalEvidence([{"document_id": self.did, "excerpt": "mock"}], [], [], [], None)

    def interrupt(db, engine, doc, text, job):
        Engine.did = doc.id
        raise SystemExit

    monkeypatch.setattr(duplication, "LightRAGRetrievalEngine", Engine)
    monkeypatch.setattr(services, "index_in_engine", interrupt)
    tc.post(url + "/duplicate", json=append_target)
    with pytest.raises(SystemExit):
        work()
    with SessionLocal() as db:
        assert db.get(Document, Engine.did).knowledge_base_id != dest
        assert not services._query_lightrag(db, Engine(), "test", [dest], 5).sources


def test_append_preserves_amendment_to_duplicate(sample, append_target):
    from app.models import LegalInstrumentRelation

    tc, url, folder = sample
    dest = append_target["target_id"]
    with SessionLocal() as db:

        def inst(n):
            d = db.query(Document).filter_by(knowledge_base_id=folder.name, original_filename=n).one()
            return db.query(LegalInstrument).filter_by(document_id=d.id).one()

        a, b = inst("a"), inst("b")
        old = db.query(Document).filter_by(knowledge_base_id=dest).one()
        db.add(LegalInstrument(knowledge_base_id=dest, document_id=old.id))
        db.add(
            LegalInstrumentRelation(
                knowledge_base_id=folder.name,
                source_instrument_id=b.id,
                target_instrument_id=a.id,
                relation="AMENDS",
                review_status="verified",
            )
        )
        db.commit()
    result = tc.post(url + "/duplicate", json=append_target).json()
    work()
    assert tc.get("/api/v1/duplication-jobs/" + result["id"]).json()["status"] == "completed"
    with SessionLocal() as db:
        relation = db.query(LegalInstrumentRelation).filter_by(knowledge_base_id=dest).one()
        target = db.get(LegalInstrument, relation.target_instrument_id)
        assert target.knowledge_base_id == dest and target.status == "amended"


def test_append_rejects_stale_preview(sample, append_target):
    tc, url, folder = sample
    assert (
        tc.post(
            url + "/duplicate-preview", json={"mode": "append", "target_id": append_target["target_id"]}
        ).json()["documents"]
        == 1
    )
    with SessionLocal() as db:
        db.query(Document).filter_by(
            knowledge_base_id=folder.name, original_filename="failed"
        ).one().status = "completed"
        db.commit()
    result = tc.post(url + "/duplicate", json=append_target)
    assert result.status_code == 409 and "PREVIEW_CHANGED" in result.text
    assert (
        tc.post(
            url + "/duplicate", json={"mode": "append", "target_id": append_target["target_id"]}
        ).status_code
        == 409
    )
    assert not tc.get("/api/v1/duplication-jobs").json()


def test_append_reuses_archived_schema(sample, append_target):
    tc, url, folder = sample
    dest = append_target["target_id"]
    for i in range(2):
        if i:
            with SessionLocal() as db:
                db.query(Document).filter_by(
                    knowledge_base_id=folder.name, original_filename="failed"
                ).one().status = "completed"
                db.commit()
        append_target["preview_token"] = tc.post(
            url + "/duplicate-preview", json={"mode": "append", "target_id": dest}
        ).json()["preview_token"]
        tc.headers["Idempotency-Key"] = "case" + str(i)
        result = tc.post(url + "/duplicate", json=append_target).json()
        work()
        assert tc.get("/api/v1/duplication-jobs/" + result["id"]).json()["status"] == "completed"
    with SessionLocal() as db:
        assert db.query(DocumentMetadataTemplate).filter_by(knowledge_base_id=dest, name="Land").count() == 1


def test_append_retry_skips_new_duplicate(sample, append_target):
    tc, url, folder = sample
    dest = append_target["target_id"]
    with SessionLocal() as db:
        db.query(Document).filter_by(
            knowledge_base_id=folder.name, original_filename="failed"
        ).one().status = "completed"
        db.commit()
    append_target["preview_token"] = tc.post(
        url + "/duplicate-preview", json={"mode": "append", "target_id": dest}
    ).json()["preview_token"]
    (folder / "b").unlink()
    result = tc.post(url + "/duplicate", json=append_target).json()
    work()
    status = "/api/v1/duplication-jobs/" + result["id"]
    assert tc.get(status).json()["failed"] == 1
    with SessionLocal() as db:
        db.add(
            Document(
                knowledge_base_id=dest,
                original_filename="later",
                stored_filename="later",
                storage_path="later",
                file_size=1,
                mime_type="text/markdown",
                checksum_sha256=hashlib.sha256(b"b").hexdigest(),
                status="completed",
            )
        )
        db.commit()
    assert tc.post(status + "/retry").is_success
    work()
    data = tc.get(status).json()
    assert data["status"] == "completed" and data["skipped"] == 2 and data["completed"] == 1
    assert data["source_name"] == "Land Law" and data["name"] == "Existing"


def test_append_duplicate_after_indexing(sample, append_target, monkeypatch):
    from app import duplication, services

    tc, url, _ = sample
    dest = append_target["target_id"]
    remote = {"existing"}

    class Engine:
        enabled = True

        def list_remote_documents(self):
            return [dict(knowledge_base_id=dest, document_id=i, id=i) for i in remote]

        def delete_remote_documents(self, keys):
            remote.difference_update(keys)

    def upload_during_index(db, engine, doc, text, job):
        remote.add(doc.id)
        with SessionLocal() as other:
            other.add(
                Document(
                    knowledge_base_id=dest,
                    original_filename="later",
                    stored_filename="later",
                    storage_path="later",
                    file_size=1,
                    mime_type="text/markdown",
                    checksum_sha256=hashlib.sha256(b"b").hexdigest(),
                    status="completed",
                )
            )
            other.commit()

    monkeypatch.setattr(duplication, "LightRAGRetrievalEngine", Engine)
    monkeypatch.setattr(services, "index_in_engine", upload_during_index)
    result = tc.post(url + "/duplicate", json=append_target).json()
    work()
    status = "/api/v1/duplication-jobs/" + result["id"]
    assert tc.get(status).json()["status"] == "queued"
    work()
    data = tc.get(status).json()
    assert data["status"] == "completed" and data["skipped"] == 2 and data["completed"] == 0
    assert remote == {"existing"}
    with SessionLocal() as db:
        assert db.query(Document).filter_by(knowledge_base_id=dest).count() == 2
        assert db.query(DocumentMetadataTemplate).filter_by(knowledge_base_id=dest).count() == 1
