from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .legal_registry import VALID_KINDS
from .planner import RetrievalPolicy


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=8, max_length=256)


class PasswordChange(BaseModel):
    current_password: str = Field(min_length=8, max_length=256)
    new_password: str = Field(min_length=8, max_length=256)


class PasswordReset(BaseModel):
    password: str = Field(min_length=8, max_length=256)


class UserOut(ORMModel):
    id: str
    username: str
    display_name: str | None = None
    role: str
    group_id: str | None = None
    is_active: bool
    created_at: datetime


class UserCreate(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=8, max_length=256)
    display_name: str | None = Field(default=None, max_length=200)
    role: Literal["user", "manager", "admin"] = "user"
    group_id: str | None = None


class UserUpdate(BaseModel):
    display_name: str | None = Field(default=None, max_length=200)
    role: Literal["user", "manager", "admin"] | None = None
    group_id: str | None = None
    is_active: bool | None = None


class GroupOut(ORMModel):
    id: str
    name: str
    description: str | None = None
    created_at: datetime


class GroupCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)


class GroupUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)


class KnowledgeBaseCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    # Optional for UI/API callers.  The service derives a collision-safe code
    # from the display name when omitted, including for non-Latin names.
    code: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{1,118}[a-z0-9]$")
    description: str | None = None
    icon: Literal["auto", "database", "book", "document", "policy", "legal", "court", "agency"] = "auto"
    default_language: str = "auto"
    entity_schema: dict[str, Any] = Field(default_factory=dict)
    relationship_schema: dict[str, Any] = Field(default_factory=dict)


class KnowledgeBaseOut(ORMModel):
    id: str
    code: str
    name: str
    description: str | None
    icon: str
    cover_image_url: str | None = None
    default_language: str
    status: str
    retrieval_config: dict[str, Any]
    # Who may edit the KB besides admins.  The UI hides edit actions for everyone else.
    owner_user_ids: list[str] = []
    # Whether the caller may edit this KB (owner, manager of the owner's group, or admin).
    can_edit: bool = False


class KnowledgeBaseIconUpdate(BaseModel):
    icon: Literal["auto", "database", "book", "document", "policy", "legal", "court", "agency"]


class RetrievalConfigUpdate(BaseModel):
    retrieval_mode: str | None = None
    enable_vector: bool | None = None
    enable_fulltext: bool | None = None
    enable_graph: bool | None = None
    enable_lightrag: bool | None = None
    enable_reranker: bool | None = None
    planner_llm_fallback: bool | None = None
    default_top_k: int | None = Field(default=None, ge=1, le=30)
    maximum_top_k: int | None = Field(default=None, ge=1, le=50)
    maximum_graph_depth: int | None = Field(default=None, ge=1, le=3)
    citation_required: bool | None = None
    legal_awareness: bool | None = None
    exclude_invalid: bool | None = None
    authority_weight: float | None = Field(default=None, ge=0, le=1)
    recency_weight: float | None = Field(default=None, ge=0, le=1)
    status_weight: float | None = Field(default=None, ge=0, le=1)

    def merged(self, current: dict[str, Any]) -> dict[str, Any]:
        values = {key: value for key, value in self.model_dump().items() if value is not None}
        return RetrievalPolicy.model_validate({**current, **values}).model_dump()


class DocumentOut(ORMModel):
    id: str
    knowledge_base_id: str
    original_filename: str
    title: str | None
    document_type: str
    metadata_template_id: str | None = None
    metadata_template_name: str | None = None
    metadata_template_version: int | None = None
    metadata_template_fields: list[dict[str, Any]] = Field(default_factory=list)
    document_metadata: dict[str, Any] = Field(default_factory=dict)
    metadata_observations: dict[str, Any] = Field(default_factory=dict)
    metadata_status: str = "not_started"
    metadata_revision: int = 0
    published_at: date | None
    mime_type: str
    file_size: int
    status: str
    error_code: str | None
    error_message: str | None
    legal_metadata: dict[str, Any] | None
    indexed_at: datetime | None
    deleted_at: datetime | None
    purged_at: datetime | None = None
    # Latest job fields let the Documents UI observe follow-up work such as
    # legal metadata extraction even after the document itself is searchable.
    processing_job_status: str | None = None
    processing_job_type: str | None = None
    processing_job_stage: str | None = None
    processing_job_progress_percent: int | None = None
    metadata_field_states: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def list_field_review_states(self):
        from .metadata_extraction import field_review_states

        self.metadata_field_states = field_review_states(self.metadata_template_fields, self.document_metadata, self.metadata_observations)
        return self


class DocumentPageOut(BaseModel):
    items: list[DocumentOut]
    total: int
    limit: int
    offset: int
    has_legal_documents: bool
    has_completed_documents: bool
    processing_count: int


class LegalMetadataUpdate(BaseModel):
    metadata: dict[str, Any] = Field(default_factory=dict)


class DocumentMetadataUpdate(BaseModel):
    published_at: date | None = None
    values: dict[str, Any] | None = None


class MetadataFieldDefinition(BaseModel):
    key: str = Field(min_length=1, max_length=80, pattern=r"^[a-z][a-z0-9_]*$")
    label: str = Field(min_length=1, max_length=160)
    field_type: Literal["text", "textarea", "text_list", "date", "number", "select", "multi_select", "boolean"] = "text"
    required: bool = False
    fill_mode: Literal["manual", "extract"] = "manual"
    extraction_description: str | None = Field(default=None, max_length=1000)
    review_policy: Literal["evidence", "always"] = "evidence"
    batch_default_allowed: bool = False
    help_text: str | None = Field(default=None, max_length=300)
    options: list[str] = Field(default_factory=list, max_length=30)
    # Capabilities keep a metadata field useful without making every field a
    # graph node or a query filter by default.
    searchable: bool = True
    filterable: bool = False
    graph_entity_type: str | None = Field(default=None, max_length=100)
    # No Field(pattern=) here: pydantic applies pattern constraints BEFORE
    # field validators, so an empty string would fail before we could coerce
    # it to None. The pattern is enforced in validate_graph_fields below.
    graph_relationship: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def validate_graph_fields(self):
        if self.fill_mode == "extract":
            self.extraction_description = (self.extraction_description or "").strip() or None
            if not self.extraction_description:
                raise ValueError("extraction_description is required when fill_mode is extract.")
        # The web editor sends empty strings for untouched graph inputs; treat
        # them as "not set". Real values must be UPPER_SNAKE.
        self.graph_entity_type = self.graph_entity_type or None
        self.graph_relationship = self.graph_relationship or None
        if self.graph_relationship:
            import re
            if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,99}", self.graph_relationship):
                raise ValueError("graph_relationship must be UPPER_SNAKE (e.g. ISSUED_BY).")
        return self

    @model_validator(mode="after")
    def validate_options(self):
        self.options = [option.strip() for option in self.options if option.strip()]
        if self.field_type in {"select", "multi_select"} and not self.options:
            raise ValueError("Select fields must define at least one option.")
        if len(set(self.options)) != len(self.options):
            raise ValueError("Select field options must be unique.")
        if self.graph_relationship and not self.graph_entity_type:
            raise ValueError("graph_entity_type is required when graph_relationship is set.")
        return self


class DocumentTemplateRename(BaseModel):
    """Rename payload for a custom document type (display name only)."""
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=1000)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Document type name cannot be blank.")
        return value


class KnowledgeBaseRename(BaseModel):
    """Rename payload for a Knowledge Base (display name only; code is stable)."""
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=1000)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Knowledge Base name cannot be blank.")
        return value


class DocumentMetadataTemplateCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    code: str | None = Field(default=None, max_length=120, pattern=r"^[a-z0-9][a-z0-9-]{0,118}[a-z0-9]$")
    description: str | None = Field(default=None, max_length=1000)
    base_document_type: Literal["general", "legal", "regulation", "contract"] = "general"
    fields: list[MetadataFieldDefinition] = Field(default_factory=list, max_length=30)

    @field_validator("fields")
    @classmethod
    def unique_field_keys(cls, value: list[MetadataFieldDefinition]) -> list[MetadataFieldDefinition]:
        keys = [field.key for field in value]
        if len(set(keys)) != len(keys):
            raise ValueError("Document metadata field keys must be unique.")
        return value

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Document type name cannot be blank.")
        return value


class DocumentMetadataTemplateUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=1000)
    base_document_type: Literal["general", "legal", "regulation", "contract"] | None = None
    fields: list[MetadataFieldDefinition] | None = Field(default=None, max_length=30)

    @field_validator("fields")
    @classmethod
    def unique_field_keys(cls, value: list[MetadataFieldDefinition] | None) -> list[MetadataFieldDefinition] | None:
        if value is None:
            return None
        keys = [field.key for field in value]
        if len(set(keys)) != len(keys):
            raise ValueError("Document metadata field keys must be unique.")
        return value

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("Document type name cannot be blank.")
        return value


class DocumentMetadataTemplateOut(ORMModel):
    id: str
    code: str
    name: str
    description: str | None
    base_document_type: str
    fields: list[dict[str, Any]] = Field(default_factory=list)
    version: int
    is_active: bool
    is_system: bool = False
    usage_count: int = 0


from .metadata_search import MetadataPredicate


class QueryFilters(BaseModel):
    metadata_predicates: list[MetadataPredicate] = Field(default_factory=list, max_length=20)
    published_from: date | None = None
    published_to: date | None = None
    as_of_date: date | None = None
    include_historical: bool = False
    metadata: dict[str, str] = Field(default_factory=dict, max_length=20)


class LegalInstrumentOut(ORMModel):
    id: str
    knowledge_base_id: str
    document_id: str
    family_id: str | None
    kind: str
    authority_level: int
    official_title: str | None
    official_number: str | None
    issuer: str | None
    jurisdiction: str | None
    version_label: str | None
    enacted_year: int | None
    effective_from: date | None
    effective_to: date | None
    status: str
    status_source: str
    status_reason: str | None
    review_status: str
    source_uri: str | None
    source_reference: str | None
    legal_work_key: str | None
    document_class: str | None
    version_role: str | None
    version_date: date | None
    reviewed_at: datetime | None
    reviewed_by: str | None


class LegalInstrumentUpdate(BaseModel):
    kind: str | None = Field(default=None, pattern="^(" + "|".join(VALID_KINDS) + ")$")
    authority_level: int | None = Field(default=None, ge=0, le=100)
    effective_from: date | None = None
    effective_to: date | None = None
    status: str | None = Field(default=None, pattern="^(in_force|amended|superseded|repealed|not_yet_effective|unknown)$")
    family_id: str | None = None
    version_label: str | None = Field(default=None, max_length=120)
    source_uri: str | None = Field(default=None, max_length=2000)
    source_reference: str | None = Field(default=None, max_length=500)


class TokenCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = None
    allowed_knowledge_base_ids: list[str] = Field(default_factory=list, max_length=100)
    allowed_tools: list[str] = Field(default_factory=list, max_length=10)
    allowed_scopes: list[str] = Field(default_factory=list, max_length=5)
    allowed_ingest_knowledge_base_id: str | None = None
    expires_at: datetime | None = None
    # Unset limits take the defaults of the token's kind (TOKEN_DEFAULT_LIMITS in main.py).
    requests_per_minute: int | None = Field(default=None, ge=1, le=10000)
    max_concurrent_requests: int | None = Field(default=None, ge=1, le=100)
    query_timeout_seconds: int = Field(default=60, ge=1, le=300)


class TokenLimitsUpdate(BaseModel):
    """Raise or lower an existing token's budget without issuing a new secret."""
    requests_per_minute: int | None = Field(default=None, ge=1, le=10000)
    max_concurrent_requests: int | None = Field(default=None, ge=1, le=100)
    query_timeout_seconds: int | None = Field(default=None, ge=1, le=300)


class TokenOut(ORMModel):
    id: str
    name: str
    token_prefix: str
    allowed_knowledge_base_ids: list[str]
    allowed_tools: list[str]
    allowed_scopes: list[str]
    allowed_ingest_knowledge_base_id: str | None
    status: str
    expires_at: datetime | None
    requests_per_minute: int
    max_concurrent_requests: int
    query_timeout_seconds: int


class TokenCreated(TokenOut):
    token: str


class QueryRequest(BaseModel):
    query: str = Field(min_length=1, max_length=10_000)
    knowledge_base_ids: list[str] = Field(default_factory=list, max_length=100)
    filters: QueryFilters = Field(default_factory=QueryFilters)
    response_mode: Literal["evidence", "answer", "both"] = Field(default="both", description=(
        "Use \"evidence\" when you write the final answer yourself: it returns the same sources several seconds sooner, without "
        "a server-written answer. Answer only from the source excerpts, cite their [S#] next to each claim and report the "
        "warnings. insufficient_evidence is then true only when nothing was found, so decide whether the excerpts answer the "
        "question and say so when they do not. Document counts and direct legal-registry lookups still return a finished answer "
        "(metadata.answer_origin is \"registry\"): use that answer, because it can hold findings no source repeats. \"answer\" and \"both\" add a cited answer written by the server."))
    max_sources: int = Field(default=10, ge=1, le=20)
    language: str = "auto"


class DocumentInventoryRequest(BaseModel):
    """Deterministic document-registry summary request for MCP clients."""
    filters: QueryFilters = Field(default_factory=QueryFilters)
    query: str | None = Field(default=None, min_length=1, max_length=10_000)
    scope: Literal["all", "current"] = "all"
    include_documents: bool = True
    max_documents: int = Field(default=500, ge=1, le=500)


class ImpactRequest(BaseModel):
    subject: str = Field(min_length=1, max_length=500)
    scenario: str = Field(min_length=1, max_length=1000)
    entity_id: str | None = None
    knowledge_base_ids: list[str] = Field(default_factory=list, max_length=100)
    include_indirect: bool = True
    max_depth: int = Field(default=2, ge=1, le=3)


class EntityCreate(BaseModel):
    name: str = Field(min_length=1, max_length=500)
    entity_type: str = Field(default="Concept", min_length=1, max_length=100)
    description: str | None = None
    aliases: list[str] = Field(default_factory=list, max_length=50)
    attributes: dict[str, Any] = Field(default_factory=dict)
    confidence: float | None = Field(default=None, ge=0, le=1)
    document_id: str | None = None
    excerpt: str | None = Field(default=None, max_length=5000)


class EntityOut(ORMModel):
    id: str
    knowledge_base_id: str
    name: str
    canonical_name: str
    identity_key: str
    entity_type: str
    description: str | None
    aliases: list[str]
    confidence: float | None
    origin: str
    review_status: str
    is_legal: bool
    source_count: int
    attributes: dict[str, Any] = Field(default_factory=dict)


class EntityUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=500)
    entity_type: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=5000)
    aliases: list[str] | None = Field(default=None, max_length=50)
    attributes: dict[str, Any] | None = None


class RelationshipCreate(BaseModel):
    source_entity_id: str
    target_entity_id: str
    relationship_type: str = Field(min_length=1, max_length=100)
    description: str | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    document_id: str | None = None
    excerpt: str | None = Field(default=None, max_length=5000)


class RelationshipOut(ORMModel):
    id: str
    knowledge_base_id: str
    source_entity_id: str
    target_entity_id: str
    relationship_type: str
    description: str | None
    confidence: float | None
    origin: str
    review_status: str
    is_legal: bool
    source_count: int
    attributes: dict[str, Any] = Field(default_factory=dict)


class RelationshipUpdate(BaseModel):
    relationship_type: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=5000)
    confidence: float | None = Field(default=None, ge=0, le=1)


class LegalRelationshipReview(BaseModel):
    status: str = Field(pattern="^(verified|rejected)$")
    note: str | None = Field(default=None, max_length=2000)


class GraphLayoutItem(BaseModel):
    entity_id: str
    x: float = Field(ge=-100_000, le=100_000)
    y: float = Field(ge=-100_000, le=100_000)


class GraphLayoutUpdate(BaseModel):
    items: list[GraphLayoutItem] = Field(max_length=500)


class QueryFeedbackCreate(BaseModel):
    rating: int = Field(ge=-1, le=1)
    comment: str | None = Field(default=None, max_length=2000)
