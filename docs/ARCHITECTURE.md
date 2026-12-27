# Architecture (NODE_1)

## Request flow

```mermaid
flowchart LR
    C[Client] -->|Bearer JWT + query| V[Verify JWT]
    V -->|401 if invalid| C
    V -->|tenant_id, role_level| T[Open transaction, set identity]
    Q[Embed query on CPU] --> S
    T --> S[SELECT with WHERE tenant and role]
    subgraph PG["PostgreSQL 16, pgvector 1.0"]
        S --> R[Row-level security: same rule again]
        R --> D[("chunks, one partition per tenant")]
    end
    S -->|permitted rows only| C
```

## Identity contract

HS256 token, at most 900 s from `iat` to `exp`. The algorithm is fixed in code, never read from the token.

| Claim | Rule |
|---|---|
| `iss`, `aud` | must equal `rbac-rag`, `rbac-rag-api` |
| `iat`, `exp`, `sub` | required |
| `tenant_id` | text matching `^[a-z0-9][a-z0-9_-]{0,62}$` |
| `role_level` | integer 1 to 4; text and booleans are rejected |

## Routes

FastAPI serves the OpenAPI document at `/openapi.json` and `/docs`.

| Route | Body | Result |
|---|---|---|
| `POST /v1/search` | `query`, `top_k` (1-50, default 10) | 200 with `hits` |
| `POST /v1/documents` | `doc_id`, `chunks[]` of `content`, `min_role` | 201 with the number `inserted`; 403 if `min_role` is above the caller's level |
| `GET /healthz` | none | 200 when the database answers |

Unknown body fields get 422, so a `tenant_id` in the body is an error and not silently ignored. Text longer than the model's
256 tokens also gets 422, because the model would ignore the rest of it. A body over 5 MB gets 413,
before the token is checked. When the database is unreachable, or 4 uploads are
already running, the API answers 503.

## Schema decisions

The schema is [db/01_schema.sql](../db/01_schema.sql).

- **Two layers.** The `WHERE` clause and RLS state the same rule. The tests remove each one and show that the other holds.
- **The API is not the table owner.** Owners and superusers bypass RLS, so the API logs in as `rbac_app`.
- **Identity is transaction-local.** `set_config(..., true)` ends with the transaction, so a pooled connection carries nothing over.
- **One partition per tenant, each with its own HNSW index.** Another tenant's chunks are never visited, which raises recall. The
  API does not own the table, so it cannot create partitions. It calls `add_tenant`, a function that runs as the owner and can do
  only that, before it stores a document. Searches and uploads by other tenants
  carry on while a partition is added.
- **Vectors stay in the row (`STORAGE PLAIN`).** By default PostgreSQL moves them out of rows over about 2 kB, and exact search
  then needs extra page reads for each chunk.
- **B-tree instead of GIN.** The original brief asked for GIN. GIN indexes arrays and documents; `(tenant_id, min_role)` is a
  plain equality plus range, which a B-tree serves directly.
- **Exact search for small permitted sets.** Each search first counts the caller's permitted chunks, stopping at 5,001. Up to
  5,000 it compares all of them. Above that it lets PostgreSQL choose, usually HNSW, and falls back to exact search if the page
  comes back short. PostgreSQL cannot be left to make this choice: it relies on statistics that can be out of date, so it can pick
  HNSW for a role that has become rare and return too few chunks. `tests/test_recall.py` reproduces that.
- **Statements are not prepared**, so each plan uses the caller's real tenant size.
- **A repeated upload adds nothing.** A chunk with the same `doc_id`, level and text is skipped, so a client can retry safely.
  The same text at another level is stored, because skipping it would tell a low role that a chunk it cannot read exists. New
  text under an existing `doc_id` is added beside the old text and does not replace it.

## Dependencies

FastAPI, Pydantic v2, pydantic-settings, psycopg 3 with its pool, PyJWT, sentence-transformers (CPU PyTorch), uvicorn.
Development: pytest, httpx, ruff, mypy, datasets.
