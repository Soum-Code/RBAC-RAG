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
| 1,000 chunks | 9% | 91% | **100%** |
| 100 chunks | 1% | 75% | **100%** |

Nothing raises an error in any of these cases. This API gives each tenant its own partition, counts what the caller may see, and
compares every chunk when there are 5,000 or fewer. Across 100 attacks it returned no unauthorized chunk, and at every size measured
it adds less than 10 ms to an unfiltered search.

## Results

Measured on 100,000 Wikipedia passages (`BeIR/nq`), 200 queries x 3 repeats, PostgreSQL 16, pgvector 1.0.0, on a Ryzen 7 8840HS laptop.

The first two columns are plain pgvector (`ef_search` = 100) on one table shared by all tenants. The third is this API's search on that same table,
so the last two columns show what partitioning adds.

**Recall@10** (share of the correct top 10 returned; higher is better)

| Chunks the caller may see | HNSW, iterative scan off | HNSW, iterative scan on | API search, one shared table | **This API** (partitioned) |
|---:|---:|---:|---:|---:|
| 50,000 | 0.987 | 0.987 | 0.987 | **0.992** |
| 12,514 | 0.923 | 0.955 | 0.955 | **0.972** |
| 10,000 | 0.884 | 0.958 | 0.958 | **0.997** |
| 2,489 | 0.246 | 0.913 | 1.000 | **1.000** |
| 1,000 | 0.091 | 0.905 | 1.000 | **1.000** |
| 243 | 0.020 | 0.890 | 1.000 | **1.000** |
| 100 | 0.010 | 0.746 | 1.000 | **1.000** |
| 19 | 0.001 | 0.327 | 1.000 | **1.000** |

**p95 latency in ms** (lower is better)

| Chunks the caller may see | HNSW, iterative scan off | HNSW, iterative scan on | API search, one shared table | **This API** (partitioned) |
|---:|---:|---:|---:|---:|
| 50,000 | 15.6 | 16.0 | 20.5 | **20.6** |
| 12,514 | 15.0 | 16.7 | 22.5 | **20.6** |
| 10,000 | 15.3 | 17.8 | 23.3 | **20.1** |
| 2,489 | 15.4 | 33.1 | 24.7 | **24.3** |
| 1,000 | 14.5 | 61.4 | 18.7 | **18.3** |
| 243 | 15.3 | 113.5 | 16.1 | **16.3** |
| 100 | 15.2 | 137.0 | 15.4 | **15.4** |
| 19 | 28.1 | 163.1 | 15.2 | **14.7** |

Unfiltered search over all chunks: recall 0.992, p95 16.0 ms. Embedding a query takes a further 17 ms (median).

| Target ([spec](docs/SPEC.md)) | Result | |
|---|---|---|
| 0 unauthorized chunks in 100 attacks | 0 | Met |
| 20 of 20 permitted requests succeed | 20 | Met |
| Leak checks detect 3 of 3 deliberately removed controls | 3 | Met |
| 0 leaks with the `WHERE` filter removed (row-level security alone) | 0 | Met |
| Recall@10 at least 0.95 at every size | lowest 0.972 | Met |
| Full page of results | 100% | Met |
| p95 at most 10 ms above unfiltered search | at most +8.3 ms | Met, after two misses |
| Containers use at most 6 GB | about 1.0 GB | Met |

### How the speed target was met

The first version missed it: +32.0 ms at 2,489 permitted chunks and +12.9 ms at 1,000. The target stayed the same and the design changed:

1. **One partition per tenant**, each with its own HNSW index. This raised the lowest recall from 0.951 to 0.973 in that run and fixed the
   1,000-chunk case (+6.1 ms), but 2,489 chunks still cost +20.7 ms.
2. **Vectors stored inside the row.** I had blamed scattered rows, and step 1 showed that was wrong. PostgreSQL moves a vector out of
   any row over about 2 kB, so comparing 2,489 chunks took 7,500 extra page reads. `STORAGE PLAIN` stops that.
3. **One round trip fewer**, because the counting query also turns the index off when the count is small.

With all three, the slowest case is +8.3 ms. Steps 2 and 3 did most of that: the same search on one shared table costs +8.7 ms.
Partitioning mainly buys recall for callers who may see 10,000 chunks or more.

### How far to trust this

- **Between 2,489 and 5,000 permitted chunks nothing was measured.** The API still compares every chunk there, so the cost grows with
  the count and probably passes 10 ms before 5,000.
- **A small share of a very large tenant was not measured.** A caller who may see more than 5,000 chunks gets the HNSW index, tested
  down to a quarter of the tenant's chunks. Recall can be lower when the share is much smaller.
- **The design was tuned on these 200 queries**, so they are not an independent test of it.
- **Noise:** two identical baseline runs differed by 0.42 ms at p95. Other programs were running, so absolute times would be lower on
  an idle machine.
- **Many tenants:** in a separate check with 20 chunks each, search p95 was 8.6 ms with 10 tenants and 8.1 ms with 1,000. A tenant's first
  upload creates its partition and took about 30 ms. More than 1,000 tenants was not tested.
- **Searches during uploads:** both share one embedding model. While 100 long chunks were being added, a search waited up to 0.17 s for
  its embedding. At most 4 uploads run at once and further ones get a 503, so they cannot block other tenants completely. The tables
  above were measured without uploads running.
- **Larger pages:** the tables are for 10 results. For 50, the most the API allows, recall@50 was 0.957 at 12,514 permitted chunks and
  0.991 or better at 10,000 and 50,000, with a wider and slower index scan. Latency was not benchmarked for that size.

## Run it

Needs Docker Desktop. In PowerShell:

```powershell
Copy-Item .env.example .env
docker compose up -d --build --wait
docker compose exec api python scripts/smoke.py
```

The last command adds a confidential document, then checks that an executive finds it and that an employee and another tenant do
not. The API is at <http://127.0.0.1:8010/docs>. The values in `.env.example` are public. For anything but local use, change
them before the first start: the database keeps the passwords it was created with.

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
        E --> D[("one partition<br/>per tenant")]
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
about 13 minutes and rewrites `bench/results.json`.

```powershell
uv run python bench/prepare.py
uv run python bench/run.py
```

## Limits

- 100 passing attacks do not prove that no leak exists. They cover known failure points.
- There is no LLM here, so prompt injection is out of scope. This API limits what an LLM can be given, not what it does with it.
- A token works until it expires (15 minutes at most), even if the role was revoked.
- A chunk stored with the wrong role label is served under that label. Uploading it again at a higher level adds a second copy and
  leaves the first one readable. The API cannot change or delete a chunk; the database owner has to.
- Tenants and roles in the benchmark are synthetic and assigned at random.

## Licence

[MIT](LICENSE). The benchmark corpus is CC BY-SA 4.0 and is downloaded, not included.
