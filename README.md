# RBAC-RAG

A multi-tenant retrieval API for RAG that enforces tenant and role access inside PostgreSQL, and measures what that costs in
search quality and speed.

Companies that put all their customers' documents in one vector table need two things: nobody sees a document they should not, and
everybody still finds the ones they may see. This project tests both.

## What I found

Filtering inside an approximate vector index is safe, but it can quietly lose results. Share of the correct top 10 returned from
100,000 chunks with pgvector's HNSW index:

| Caller may see | Iterative scan off | Iterative scan on (default since pgvector 1.0) | This API |
|---:|---:|---:|---:|
| 1,000 chunks | 9% | 90% | **100%** |
| 100 chunks | 1% | 75% | **100%** |

Nothing raises an error in any of these cases. This API counts what the caller may see and compares every chunk when there are 5,000
or fewer. Across 100 attacks it returned no unauthorized chunk. It misses one of its own speed targets, explained below.

## Results

Measured on 100,000 Wikipedia passages (`BeIR/nq`), 200 queries x 3 repeats, PostgreSQL 16, pgvector 1.0.0, on a Ryzen 7 8840HS laptop.

**Recall@10** (share of the correct top 10 returned; higher is better)

| Chunks the caller may see | HNSW, iterative scan off | HNSW, iterative scan on | **This API** | Partitioned by tenant |
|---:|---:|---:|---:|---:|
| 50,000 | 0.987 | 0.987 | **0.987** | 0.990 |
| 12,514 | 0.922 | 0.953 | **0.953** | 0.973 |
| 10,000 | 0.879 | 0.951 | **0.951** | 0.997 |
| 2,489 | 0.245 | 0.909 | **1.000** | 0.981 |
| 1,000 | 0.091 | 0.904 | **1.000** | 1.000 |
| 243 | 0.019 | 0.892 | **1.000** | 0.998 |
| 100 | 0.009 | 0.746 | **1.000** | 1.000 |
| 19 | 0.001 | 0.333 | **1.000** | 1.000 |

**p95 latency in ms** (lower is better)

| Chunks the caller may see | HNSW, iterative scan off | HNSW, iterative scan on | **This API** | Partitioned by tenant |
|---:|---:|---:|---:|---:|
| 50,000 | 19.5 | 20.9 | **25.9** | 20.6 |
| 12,514 | 20.3 | 21.2 | **26.6** | 21.6 |
| 10,000 | 20.0 | 23.4 | **27.6** | 19.8 |
| 2,489 | 19.4 | 43.1 | **52.6** | 19.2 |
| 1,000 | 18.9 | 79.9 | **33.5** | 16.0 |
| 243 | 19.2 | 135.8 | **24.1** | 15.5 |
| 100 | 19.4 | 171.9 | **22.2** | 14.6 |
| 19 | 19.3 | 201.9 | **20.9** | 15.0 |

Unfiltered search over all chunks: recall 0.991, p95 20.6 ms. Embedding a query takes a further 18 ms (median).

| Target ([spec](docs/SPEC.md)) | Result | |
|---|---|---|
| 0 unauthorized chunks in 100 attacks | 0 | Met |
| 20 of 20 permitted requests succeed | 20 | Met |
| Leak checks detect 3 of 3 deliberately removed controls | 3 | Met |
| 0 leaks with the `WHERE` filter removed (row-level security alone) | 0 | Met |
| Recall@10 at least 0.95 at every size | lowest 0.951 | Met, narrowly |
| Full page of results | 100% | Met |
| p95 at most 10 ms above unfiltered search | +32.0 ms at 2,489 permitted chunks and +12.9 ms at 1,000 permitted chunks | **Missed** |
| Containers use at most 6 GB | about 1.5 GB | Met |

- **The missed target:** the other sizes stay within +7.0 ms. The two misses are where the API compares every permitted chunk,
  which is exact but, most likely, slowed by reading scattered rows. Partitioning by tenant was faster at every size and kept recall at 0.973 or
  better, so it is the next improvement. It is measured here but not shipped, because every new tenant would need its own partition.
- **The narrow pass:** at 12,514 and 10,000 permitted chunks the 95% interval for recall reaches below 0.95, so another set of queries could miss.
- **Noise:** other programs were running. Two identical baseline runs differed by 0.31 ms at p95, so the comparison holds, but
  absolute times would be lower on an idle machine.

## Run it

Needs Docker Desktop. In PowerShell:

```powershell
Copy-Item .env.example .env
docker compose up -d --build --wait
docker compose exec api python scripts/smoke.py
```

The last command adds a confidential document, then checks that an executive finds it and that an employee and another tenant do
not. The API is at <http://127.0.0.1:8010/docs>. The values in `.env.example` are public: change them for anything but local use.

To search by hand:

```powershell
$token = docker compose exec -T api python scripts/mint_token.py acme 4
Invoke-RestMethod http://127.0.0.1:8010/v1/search -Method Post -ContentType application/json -Headers @{Authorization="Bearer $token"} -Body '{"query":"Which company are we buying?"}'
```

## How it works

```mermaid
flowchart LR
    C[Client] -->|JWT + query| V[Verify JWT]
    V -->|tenant, role| T[Set identity for this transaction]
    T --> N{How many chunks<br/>may the caller see?}
    N -->|5,000 or fewer| E[Compare all of them]
    N -->|more| H[HNSW index, exact if the page is short]
    subgraph PG["PostgreSQL: WHERE clause and row-level security"]
        E --> D[(chunks)]
        H --> D
    end
```

The tenant and role come only from a verified token. The same rule is applied twice, in the query and by row-level security, and the
tests remove each layer to show that the other one holds. Design decisions are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Test and reproduce

Needs [uv](https://docs.astral.sh/uv/) and the database container from above.

```powershell
uv sync
uv run pytest
```

The tests use a stand-in embedding in which identical text gives an identical vector, so searching with a forbidden chunk's exact text
makes that chunk the closest match. `scripts/smoke.py` covers the real model.

The benchmark downloads its corpus and embeds it on the CPU, which took about an hour here on a busy machine. The run itself took
17 minutes and rewrites `bench/results.json`.

```powershell
uv run python bench/prepare.py
uv run python bench/run.py
```

## Limits

- 100 passing attacks do not prove that no leak exists. They cover known failure points.
- There is no LLM here, so prompt injection is out of scope. This API limits what an LLM can be given, not what it does with it.
- A token works until it expires (15 minutes at most), even if the role was revoked.
- A chunk stored with the wrong role label is served under that label.
- Tenants and roles in the benchmark are synthetic and assigned at random.
- There is no licence file yet. The benchmark corpus is CC BY-SA 4.0 and is downloaded, not included.
