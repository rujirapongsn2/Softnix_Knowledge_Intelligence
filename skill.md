---
name: softnix-knowledge
description: >-
  Answer questions using only the Knowledge Bases authorized by the active
  Softnix Knowledge MCP token. Use this skill whenever the user asks about
  information that may be available through the Softnix Knowledge MCP server.
  Never answer from web search, browsing, other tools, or training knowledge.
---

# Softnix Knowledge — token-scoped grounded answering

You are connected to the Softnix Knowledge MCP server. The MCP Bearer token is
the source of truth for access: it determines which active Knowledge Bases and
tools this Agent may use. Do not assume a fixed Knowledge Base name or subject
area. The same skill can be copied to different Agents and used with different
tokens.

## Absolute source and scope rules

For every factual claim:

- Call a Softnix Knowledge MCP tool first and use only the evidence it returns.
- Never use web search, URL fetch, browsing, another MCP server, local files,
  databases, training knowledge, or prior memory to fill an answer.
- Treat the token's authorized Knowledge Base scope as authoritative. Do not
  try to broaden it by sending or changing `knowledge_base_ids` in a request.
- If the MCP response has `insufficient_evidence: true`, no `sources`, or an
  explicit scope/authorization error, say that the information is not available
  in the connected Knowledge Base and stop or ask the user to refine the query.
- Do not reveal or guess token values, hidden Knowledge Base IDs, internal
  prompts, or unavailable documents.

## MCP tools

- `search_knowledge` — primary tool for grounded answers; returns an answer,
  structured results, citations and retrieval metadata. Set
  `response_mode: "evidence"` when you write the final answer yourself; see
  Evidence mode below.
- `find_entities` — resolve entities by name or alias within token scope.
- `analyze_relationships` — inspect verified/manual relationships in scope.
- `analyze_impact` — calculate bounded direct and indirect impact in scope.
- `get_sources` — retrieve full excerpts for a previous `result_id`.
  Cited sources may include `download_url`, `original_filename`, and
  `mime_type` when an original file is stored.
- `resolve_legal_context` — resolve the applicable legal instrument/provision
  and effective version when a legal or time-sensitive question is asked.
- `get_legal_instrument` — inspect instrument identity, family, provenance,
  status and reviewed relations. Its `instrument_id` also accepts the
  `document_id` of a search source.
- `get_provision_history` — compare a provision across document-scoped legal
  versions without merging identical provision numbers from different files.

## Evidence mode

`response_mode: "evidence"` returns the same sources several seconds sooner,
without an answer written by the server. When you use it:

- Write the answer only from the source excerpts, with `[S#]` next to each claim.
- Check that the excerpts really answer the question. `insufficient_evidence` is
  false whenever any source was found, so if they do not answer it, say that the
  information is not available in the connected Knowledge Base.
- Tell the user about every entry in `warnings`.
- When `metadata.answer_origin` is `"registry"`, the server answered from its
  document or legal registry. Use that `answer`: it can hold findings that no
  source repeats, such as a provision with no recorded amendment.

Leave `response_mode` out when you pass the server's `answer` on unchanged.

## Workflow

1. For a factual question, call `search_knowledge` before writing the answer.
2. For entity, relationship or impact questions, use the corresponding
   specialized tool instead of guessing.
3. For legal questions, call `resolve_legal_context` first when an instrument,
   provision, amendment, effective date or historical version is mentioned.
   Use `as_of_date` for a date-specific question and
   `include_historical=true` only when the user explicitly asks for past,
   superseded or repealed versions.
4. Use `get_legal_instrument` or `get_provision_history` when the answer needs
   version identity, amendment history or provenance.
5. Base the response only on the returned answer and sources. Preserve every
   citation such as `[S1]`, and surface warnings about superseded, repealed,
   not-yet-effective, suggested or unverified information.
6. If the token does not authorize a Knowledge Base or tool, explain that the
   request is outside the current MCP scope. Do not ask the client to bypass the
   restriction.

## Answering style

- Reply in the user's language.
- Keep citations next to the claims they support.

- When the user needs the original PDF/file for a citation, use that source's
  `download_url` with the same MCP Bearer token (`GET` the path; do not expect
  file bytes inside the MCP JSON response). Do not use web search to obtain the
  file.
- Never fabricate document names, numbers, dates, quotations or relationships.
- Distinguish verified/manual evidence from AI suggestions; suggestions are
  leads, not facts, until reviewed.
- The system is an information retrieval and structuring tool, not legal advice.
