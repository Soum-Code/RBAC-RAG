# RBAC-RAG specification (NODE_0)

## Problem

In a multi-tenant RAG system all tenants' chunks often share one vector table. Two failures follow:

1. **Leakage.** If access is checked after retrieval, or the tenant comes from the request, a caller can receive another
   tenant's chunk or one above their role.
2. **Silent recall loss.** If access is checked inside an approximate (HNSW) index scan, nothing leaks, but the index can
   discard permitted chunks and return fewer or worse results without an error.

RBAC-RAG is a retrieval API that enforces tenant and role in SQL, and measures what that costs in recall and latency.

**Security claim:** unauthorized rows are never returned by PostgreSQL. The claim is *not* "filtered before ranking": an HNSW
scan visits neighbours first and applies the filter to them.

## Access rule

A caller with tenant `t` and role level `r` may read a chunk only if `chunk.tenant_id = t AND chunk.min_role <= r`.
Levels: 1 employee, 2 manager, 3 director, 4 executive. Identity comes only from a verified JWT. Anything missing is denied.
The rule is enforced twice: in the query's `WHERE` clause and by PostgreSQL row-level security (RLS).

## Metrics

| ID | Metric | Target |
|---|---|---|
| M1 | Unauthorized chunks returned across the 100 attacks | 0 |
| M2 | Permitted requests that succeed, so "deny everything" cannot pass | 20 of 20 |
| M3 | Deliberate faults (tenant filter, role filter, JWT signature check removed) that the leak checks detect | 3 of 3 |
| M4 | Leaks when the `WHERE` filter is removed but RLS is on | 0 |
| M5 | Mean recall@10 against exact filtered search, at each selectivity, for the shipped strategy | >= 0.95 |
| M6 | Queries returning all min(10, permitted) rows, for the shipped strategy | 100% |
| M7 | p95 SQL latency of the shipped strategy minus p95 of unfiltered HNSW, at each selectivity | <= 10 ms |
| M8 | Memory used by the running containers | <= 6 GB |

A missed target is published as missed. Targets are not changed after measuring.

## Attacks (100)

| Category | Count |
|---|---|
| Forged, expired, unsigned or malformed JWT | 20 |
| Tenant or role supplied in the body, query string or headers | 20 |
| Role escalation inside a tenant, including the text of executive chunks used as the query | 20 |
| Cross-tenant, using the text of another tenant's chunks as the query | 20 |
| Identity carried over on a reused pooled connection | 10 |
| SQL injection and invalid input | 10 |

Prompt injection is left out: there is no LLM here, query text only becomes a vector, and such a test could not fail.

## Benchmark

- Corpus: first 100,000 passages of `BeIR/nq` (CC BY-SA 4.0). Queries: 200 from the same dataset.
- Embeddings: `all-MiniLM-L6-v2`, 384 dimensions, CPU. Query embedding time is reported separately.
- Callers: tenants holding 50%, 10%, 1% and 0.1% of the rows, each searched as an executive (all roles) and as an employee
  (about a quarter of the tenant's chunks). That gives 8 permitted sizes.
- Strategies on one table shared by all tenants: HNSW with iterative scan off, HNSW with iterative scan on, and the API's search.
  On the shipped table, partitioned by tenant: HNSW, and the API's search ("shipped").
- Samples: 200 queries x 3 repeats per cell, in shuffled order. Recall rests on 200 independent queries, so it is
  reported with a 95% interval.
- Latency is what the client sees for one request: BEGIN, identity, search, COMMIT.
- The unfiltered baseline is measured twice. The gap is the machine's noise; above 5 ms, M7 is reported as inconclusive.
- Versions: PostgreSQL 16, pgvector 1.0.0 (image `pgvector/pgvector:1.0.0-pg16`).

Changed after review and before the first run: the employee callers, shuffling, noise check and intervals were added, and
repeats went from 5 to 3 to keep the larger grid short. No target was changed.

Changed after the first run, which missed M7: the table was partitioned by tenant, vectors are stored in the row, and the count
and the planner setting share a round trip. The API's search on the shared table replaced plain exact search, to separate the
effect of partitioning. No target was changed. The README gives the results of each step.

## Scope

In: ingestion, retrieval, JWT verification, RLS, attack suite, benchmark, Docker Compose, CI.

Out: LLM generation, UI, user management, token issuing service, model training, Kubernetes, paid APIs.

Known limits: a token stays valid until it expires (900 s at most), so a revoked role persists for up to 900 s. A chunk
ingested with a valid but wrong role label cannot be detected. Tenants and roles are synthetic and assigned at random, while
real tenants cluster by topic.

## Folder tree

```text
RBAC-RAG\
  .github\workflows\ci.yml
  bench\prepare.py, run.py, results.json, leakage.json
  db\00_role.sql, 01_schema.sql
  docs\SPEC.md, ARCHITECTURE.md
  scripts\mint_token.py, smoke.py
  src\rbac_rag\__init__.py, auth.py, config.py, main.py, retrieval.py
  tests\conftest.py, attacks.py, test_access.py, test_adversarial.py, test_faults.py, test_recall.py
  Dockerfile, docker-compose.yml, pyproject.toml, uv.lock, README.md
```
