"""Engine-neutral retrieval contracts; LightRAG REST details are isolated here."""
from abc import ABC, abstractmethod
from dataclasses import dataclass
import re
import time
from typing import Any
from urllib.parse import quote

import httpx

from .config import get_settings
from .content_safety import protect_document_text, protect_query_text
from .request_budget import remaining_timeout


class RetrievalEngineError(RuntimeError):
    """Engine failure whose ``str()`` stays the stable error code.

    Existing callers match on ``str(exc)``; the human-readable cause the engine
    reported (HTTP status/body, track ``error_msg``) travels in ``detail`` so the
    worker can store it instead of collapsing everything into one bare code.
    """
    def __init__(self, code: str, detail: str | None = None):
        super().__init__(code)
        self.code = code
        self.detail = " ".join(str(detail).split())[:500] if detail else None


_DUPLICATE_MARKER = "identical content already exists"
# LightRAG's 409 when the source label is already registered, unlike its 409 for a busy pipeline.
_SOURCE_EXISTS_MARKER = "document storage already contains"
_DUPLICATE_ORIGINAL = re.compile(r"Original doc_id:\s*([A-Za-z0-9_-]+)")


# Upstream provider failures that mean "retry later with fewer parallel calls", seen inside
# LightRAG track errors. Matched case-insensitively because the engine relays provider text verbatim.
_BUDGET_EXHAUSTED = re.compile(r"in_flight_budget_exhausted|in-flight budget|payment required|insufficient credits|\b402\b", re.IGNORECASE)

# What a person is told for each engine failure; the engine's own wording follows as detail.
ENGINE_ERROR_MESSAGES = {
    "RETRIEVAL_ENGINE_DUPLICATE": "Identical content is already indexed in this Knowledge Base.",
    "RETRIEVAL_ENGINE_REJECTED": "The retrieval engine rejected this document.",
    "RETRIEVAL_ENGINE_UNAVAILABLE": "The retrieval engine could not be reached.",
    "RETRIEVAL_ENGINE_BUSY": "The retrieval engine is busy.",
    "RETRIEVAL_ENGINE_SOURCE_EXISTS": "The retrieval engine still holds an earlier copy of this document.",
    "RETRIEVAL_ENGINE_TIMEOUT": "The retrieval engine did not finish in time.",
}


def describe_engine_failure(code: str, detail: str | None, default: str) -> str:
    base = ENGINE_ERROR_MESSAGES.get(code, default)
    return f"{base} Detail: {detail}"[:2000] if detail else base


def is_duplicate_content_error(error: str | None) -> bool:
    """True when LightRAG rejected an insert because identical content is already indexed."""
    return _DUPLICATE_MARKER in (error or "").casefold() or "[duplicate:content_hash]" in (error or "").casefold()


def classify_track_failure(error_detail: str | None) -> str:
    """Map a failed LightRAG track onto a platform error code.

    Budget exhaustion is transient (the shared provider frees quota over minutes). Identical content
    that already exists is its own code so it can be resolved or explained. Anything else is REJECTED.
    """
    if _BUDGET_EXHAUSTED.search(error_detail or ""):
        return "RETRIEVAL_ENGINE_BUDGET_EXHAUSTED"
    if is_duplicate_content_error(error_detail):
        return "RETRIEVAL_ENGINE_DUPLICATE"
    return "RETRIEVAL_ENGINE_REJECTED"


# How LightRAG 1.5 words a /query/data "failure" that only means nothing matched (lightrag.py aquery_data, operate.py).
_NO_RESULT_MESSAGES = {"Query returned no results", "No relevant document chunks found.", "Query returned empty dataset."}


def _is_no_result(data: dict[str, Any]) -> bool:
    return (data.get("metadata") or {}).get("failure_reason") == "no_results" or data.get("message") in _NO_RESULT_MESSAGES


def duplicate_original_id(error: str | None) -> str | None:
    """Extract the LightRAG id of the record the duplicate collided with."""
    match = _DUPLICATE_ORIGINAL.search(error or "")
    return match.group(1) if match else None


@dataclass
class RetrievalEvidence:
    sources: list[dict]
    entities: list[dict]
    relationships: list[dict]
    paths: list[dict]
    answer: str | None = None


class RetrievalEngine(ABC):
    @abstractmethod
    def ingest_document(self, document_id: str, text: str) -> None: ...

    @abstractmethod
    def delete_document(self, document_id: str) -> None: ...

    @abstractmethod
    def query(self, query: str, knowledge_base_ids: list[str], limit: int) -> RetrievalEvidence: ...


class LightRAGRetrievalEngine(RetrievalEngine):
    """LightRAG API server adapter.

    This intentionally depends only on the stable REST boundary, not the LightRAG
    Python SDK. A knowledge-base ID becomes an isolated LightRAG workspace.
    """
    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        client: httpx.Client | None = None,
        reranker_enabled: bool | None = None,
    ):
        settings = get_settings()
        self.base_url = (base_url if base_url is not None else settings.lightrag_base_url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.lightrag_api_key
        self.timeout = settings.lightrag_timeout_seconds
        self.workspace_prefix = settings.lightrag_workspace_prefix
        # Platform reranking is performed after fusion. Do not enable the
        # LightRAG server's separate reranker unless it is configured there.
        self.reranker_enabled = False if reranker_enabled is None else reranker_enabled
        self._client = client

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    def _headers(self) -> dict[str, str]:
        return {"X-API-Key": self.api_key} if self.api_key else {}

    def _workspace(self, knowledge_base_id: str) -> str:
        return f"{self.workspace_prefix}{knowledge_base_id}"

    @staticmethod
    def _source_label(knowledge_base_id: str, document_id: str, title: str) -> str:
        """Return a source basename that survives LightRAG path normalisation.

        LightRAG reduces ``file_source`` to its basename, and that basename is
        later re-split on ``/`` by path normalisation.  A title containing a
        slash (e.g. "RFC 2616 HTTP/1.1") therefore corrupted the identity
        suffix.  The title is flattened before it is embedded; the identity
        markers themselves contain no slash.
        """
        safe_title = title.replace("/", "_")
        return f"softnix-kb={knowledge_base_id}__doc={document_id}__{safe_title}"

    @staticmethod
    def _decode_source_label(file_path: str) -> tuple[str, str, str] | None:
        # LightRAG reports either a basename or the full file_source.  Work
        # from the identity marker so a title slash (historically truncated
        # into a bogus basename "1.1") cannot hide the identity prefix: the
        # /documents registry still carries the full label, and recovering
        # those rows keeps "Process again" idempotent for sources ingested
        # before the sanitisation above.
        marker = "softnix-kb="
        # The marker must start a path segment (string start or after "/"):
        # a foreign path that merely contains the marker mid-string must not
        # decode as ours (review info), while a full file_source such as
        # "skip/<kb>/softnix-kb=...__<title with slash>" still decodes.
        idx = file_path.find(marker)
        if idx == -1 or (idx > 0 and file_path[idx - 1] != "/"):
            return None
        parts = file_path[idx + len(marker):].split("__", 2)
        if len(parts) != 3 or not parts[1].startswith("doc="):
            return None
        return parts[0], parts[1].removeprefix("doc="), parts[2]

    def _request(self, method: str, path: str, *, json: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.enabled:
            raise RuntimeError("RETRIEVAL_ENGINE_UNAVAILABLE")
        client = self._client or httpx.Client(timeout=remaining_timeout(self.timeout))
        try:
            response = client.request(method, f"{self.base_url}{path}", headers=self._headers(), json=json)
            response.raise_for_status()
            return response.json() if response.content else {}
        except httpx.HTTPStatusError as exc:
            detail = f"HTTP {exc.response.status_code} on {method} {path}: {exc.response.text[:300]}"
            if exc.response.status_code == 409:
                code = "RETRIEVAL_ENGINE_SOURCE_EXISTS" if _SOURCE_EXISTS_MARKER in exc.response.text.casefold() else "RETRIEVAL_ENGINE_BUSY"
                raise RetrievalEngineError(code, detail) from exc
            raise RetrievalEngineError("RETRIEVAL_ENGINE_REJECTED", detail) from exc
        except httpx.HTTPError as exc:
            raise RetrievalEngineError("RETRIEVAL_ENGINE_UNAVAILABLE", f"{type(exc).__name__} on {method} {path}: {exc}") from exc
        finally:
            if self._client is None:
                client.close()

    @staticmethod
    def _scoped_document_text(knowledge_base_id: str, text: str) -> str:
        """Prefix the protected text with a Knowledge Base identity header.

        LightRAG deduplicates inserted documents by a **global** content hash
        that ignores ``file_source`` and any Knowledge Base identity. The same
        document legitimately belongs to more than one Knowledge Base, and
        without this header a re-ingest into a second Knowledge Base is
        rejected as ``[DUPLICATE:content_hash]`` against the copy still living
        under the first one. Scoping the hashed content per Knowledge Base
        makes identical text in two Knowledge Bases hash differently, while a
        true duplicate within a single Knowledge Base still collides and is
        deduplicated exactly as before.
        """
        return f"[softnix-kb:{knowledge_base_id}]\n{protect_document_text(text)}"

    def ingest(self, document_id: str, knowledge_base_id: str, text: str, title: str) -> str | None:
        # LightRAG Server v1.5's InsertTextRequest accepts only text,
        # file_source, and optional chunking. LightRAG reduces this to its
        # basename in references, so keep platform identifiers in that basename.
        source_label = self._source_label(knowledge_base_id, document_id, title)
        payload = {
            "text": self._scoped_document_text(knowledge_base_id, text),
            "file_source": f"skip/{knowledge_base_id}/{source_label}",
        }
        try:
            data = self._request("POST", "/documents/text", json=payload)
        except RuntimeError as exc:
            if str(exc) != "RETRIEVAL_ENGINE_SOURCE_EXISTS":
                raise
            # A failed source from an earlier attempt is safe to replace, while
            # pending/processing sources must remain protected from duplicate ingestion.
            existing = self.find_document(document_id, knowledge_base_id)
            existing_status = str(existing.get("status") or "").lower() if existing else ""
            if existing_status == "processed":
                # A previous request may have completed in LightRAG after the
                # platform worker lost its connection or failed a later stage.
                # Reuse the canonical track instead of treating the source as
                # contention; this makes Process again idempotent and avoids
                # duplicating the source in the remote index.
                return existing.get("track_id") or existing.get("id")
            if not existing or existing_status != "failed":
                raise
            self.delete_remote_document(existing["id"])
            data = self._request("POST", "/documents/text", json=payload)
        return data.get("track_id") or data.get("id")

    def pipeline_progress(self) -> tuple | None:
        """What LightRAG's pipeline last reported; it changes with every chunk it extracts. None when unknown."""
        try:
            status = self._request("GET", "/documents/pipeline_status")
        except RuntimeError:
            return None
        history = status.get("history_messages") or []
        return (status.get("job_start"), status.get("cur_batch"), status.get("latest_message"), len(history))

    def is_healthy(self) -> bool:
        """True when LightRAG answers its health endpoint (used before re-queueing failed documents)."""
        if not self.enabled:
            return False
        try:
            return str(self._request("GET", "/health").get("status", "")).lower() == "healthy"
        except RuntimeError:
            return False

    def list_remote_documents(self) -> list[dict[str, Any]]:
        """Return every LightRAG source row with the platform identity decoded from its label.

        ``knowledge_base_id``/``document_id`` are ``None`` for rows this platform
        did not create, so callers never touch foreign records.
        """
        rows: list[dict[str, Any]] = []
        for row in self._all_remote_rows():
            identity = self._decode_source_label(str(row.get("file_path") or ""))
            rows.append({**row, "status": str(row.get("status") or "").lower(),
                         "knowledge_base_id": identity[0] if identity else None,
                         "document_id": identity[1] if identity else None,
                         "title": identity[2] if identity else None})
        return rows

    def _all_remote_rows(self) -> list[dict[str, Any]]:
        # GET /documents returns at most 1000 sources, so a larger index is read page by page; sorting by id
        # keeps the pages stable while LightRAG updates other records.
        rows: list[dict[str, Any]] = []
        page = 1
        while True:
            data = self._request("POST", "/documents/paginated", json={
                "page": page, "page_size": 200, "sort_field": "id", "sort_direction": "asc"})
            rows += [row for row in data.get("documents") or [] if isinstance(row, dict)]
            if not (data.get("pagination") or {}).get("has_next"):
                return rows
            page += 1

    def get_remote_document(self, remote_document_id: str) -> dict[str, Any] | None:
        return next((row for row in self.list_remote_documents() if row.get("id") == remote_document_id), None)

    def find_document(self, document_id: str, knowledge_base_id: str) -> dict[str, Any] | None:
        """Find this platform document in LightRAG's source registry."""
        return next((row for row in self.list_remote_documents()
                     if row["document_id"] == document_id and row["knowledge_base_id"] == knowledge_base_id), None)

    def delete_remote_document(self, remote_document_id: str) -> None:
        """Delete one failed LightRAG source and wait until it is gone."""
        self.delete_remote_documents([remote_document_id])

    def delete_remote_documents(self, remote_ids: list[str]) -> None:
        """Submit one batch and verify the entire batch with one registry scan per poll."""
        pending = set(remote_ids)
        if not pending:
            return
        result = self._request("DELETE", "/documents/delete_document", json={
            "doc_ids": sorted(pending), "delete_file": False, "delete_llm_cache": True,
        })
        if result.get("status") == "busy":
            raise RetrievalEngineError("RETRIEVAL_ENGINE_BUSY", "LightRAG refused the delete while its pipeline is busy.")
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            if pending.isdisjoint(row.get("id") for row in self.list_remote_documents()):
                return
            time.sleep(0.25)
        raise RuntimeError("RETRIEVAL_ENGINE_TIMEOUT")

    def ingest_document(self, document_id: str, text: str) -> None:
        self.ingest(document_id, "default", text, document_id)

    def track_status(self, track_id: str) -> dict:
        """Return ``{"status": "pending|processed|failed", "error": str | None}`` for a LightRAG track.

        The remote ``error_msg`` travels alongside the status so the worker can
        classify a failure as transient (e.g. upstream 402 in-flight budget
        exhausted) instead of collapsing every track failure into one terminal
        error code (F1).
        """
        data = self._request("GET", f"/documents/track_status/{quote(track_id, safe='')}")
        documents = data.get("documents", [])
        statuses = [item.get("status", "").upper() for item in documents]
        if any(status in {"FAILED", "ERROR"} for status in statuses):
            errors = [str(item.get("error_msg") or "").strip() for item in documents]
            return {"status": "failed", "error": next((error for error in errors if error), None)}
        if statuses and all(status == "PROCESSED" for status in statuses):
            return {"status": "processed", "error": None}
        return {"status": "pending", "error": None}

    def delete_document(self, document_id: str) -> None:
        # Deletion behavior is version-specific; use the document API once a
        # pinned LightRAG server version exposes its deletion contract.
        raise RuntimeError("RETRIEVAL_DELETE_NOT_CONFIGURED")

    def graph_labels(self) -> list[str]:
        """Return LightRAG node labels for a best-effort local graph sync."""
        data = self._request("GET", "/graph/label/list")
        return [item for item in data if isinstance(item, str)] if isinstance(data, list) else []

    def graph(self, label: str, max_depth: int = 1, max_nodes: int = 100) -> dict:
        return self._request("GET", f"/graphs?label={quote(label, safe='')}&max_depth={max_depth}&max_nodes={max_nodes}")

    def query(self, query: str, knowledge_base_ids: list[str], limit: int) -> RetrievalEvidence:
        if len(knowledge_base_ids) != 1:
            raise RuntimeError("MULTI_KNOWLEDGE_BASE_ENGINE_QUERY_UNSUPPORTED")
        # /query/data returns what LightRAG retrieved without having its LLM write an answer. /query wrote one on
        # every call and this adapter discarded it: on dev that answer took about 10 of a fresh query's 14 seconds.
        data = self._request("POST", "/query/data", json={
            "query": protect_query_text(query),
            "mode": "mix",
            "include_references": True,
            "include_chunk_content": True,
            "enable_rerank": self.reranker_enabled,
            "top_k": limit,
        })
        if data.get("status") != "success":
            # LightRAG answers "failure" with HTTP 200 both when nothing matched and when the query itself broke.
            if _is_no_result(data):
                return RetrievalEvidence([], [], [], [], None)
            raise RetrievalEngineError("RETRIEVAL_ENGINE_REJECTED", f"/query/data {data.get('status')!r}: {str(data.get('message'))[:300]}")
        retrieved = data.get("data") or {}
        # Each reference is one source document; its chunks carry the reference_id, in LightRAG's order.
        contents: dict[str, list[str]] = {}
        for chunk in retrieved.get("chunks", []):
            if chunk.get("reference_id") is not None:
                content = (chunk.get("content") or "").strip()
                # Remove the ingestion namespace per chunk before assembling multi-chunk references.
                content = content.removeprefix(f"[softnix-kb:{knowledge_base_ids[0]}]").lstrip()
                contents.setdefault(str(chunk["reference_id"]), []).append(content)
        sources: list[dict] = []
        requested_knowledge_base_id = knowledge_base_ids[0]
        for reference in retrieved.get("references", []):
            source_identity = self._decode_source_label(reference.get("file_path", ""))
            # The configured development LightRAG server shares one index and
            # returns only the file_source basename in references. Release only
            # evidence carrying the selected Knowledge Base's identity, filtered
            # before the limit so other Knowledge Bases cannot crowd it out.
            if source_identity is None or source_identity[0] != requested_knowledge_base_id:
                continue
            _, source_document_id, source_title = source_identity
            reference_id = reference.get("reference_id")
            sources.append({
                "citation_id": f"S{len(sources) + 1}",
                "document_id": reference.get("metadata", {}).get("document_id", source_document_id),
                "title": source_title or reference.get("file_name") or "LightRAG source",
                "chunk_id": str(reference_id if reference_id is not None else len(sources) + 1),
                "excerpt": "\n\n".join(contents.get(str(reference_id), [])) if reference_id is not None else "",
                "relevance": reference.get("score", 0.0),
            })
            if len(sources) == limit:
                break
        # LightRAG shares one index across Knowledge Bases, so only identity-checked
        # evidence is returned; the platform writes the answer from these excerpts.
        return RetrievalEvidence(sources, [], [], [], None)
