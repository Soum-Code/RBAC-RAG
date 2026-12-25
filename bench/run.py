"""Measure recall and SQL latency of filtered vector search. Run bench/prepare.py first.

Loads its own database (rbac_bench) and writes bench/results.json. The chunks are stored twice: in the shipped table,
partitioned by tenant, and in shared.chunks, one table with one HNSW index for all tenants.
"""

import json
import os
import platform
import random
import time
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
from dotenv import dotenv_values
from psycopg import Connection
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from rbac_rag.auth import Principal
from rbac_rag.config import Settings
from rbac_rag.main import load_embedder
from rbac_rag.retrieval import CONTEXT_SQL, SEARCH_SQL, search_in, to_vector

HERE = Path(__file__).parent
ENV = {**dotenv_values(HERE.parent / ".env"), **os.environ}
TOP_K, REPEATS = 10, 3
TENANTS = {"t50": 50_000, "t10": 10_000, "t1": 1_000, "t01": 100, "other": 38_900}
# every tenant is searched as an executive (all roles) and as an employee (about a quarter of its chunks)
CALLERS = [(tenant, role) for tenant in ("t50", "t10", "t1", "t01") for role in (4, 1)]

UNFILTERED_SQL = """
SELECT id, doc_id, content, min_role, 1 - (embedding <=> %(vector)s::vector) AS score
FROM chunks ORDER BY embedding <=> %(vector)s::vector LIMIT %(top_k)s
"""

# name -> (schema, planner settings applied on top of the API's own). enable_sort=off forces the HNSW index.
# None = not run as plain SQL: calls the API's own search function.
STRATEGIES: dict[str, tuple[str, dict[str, str] | None]] = {
    "shared_hnsw_iterative_off": ("shared", {"hnsw.iterative_scan": "off", "enable_sort": "off"}),
    "shared_hnsw_iterative_on": ("shared", {"enable_sort": "off"}),
    "shared_api_search": ("shared", None),  # the API's search without partitions
    "partitioned_hnsw": ("public", {"enable_sort": "off"}),
    "shipped": ("public", None),
}


def dsn(user: str, key: str, database: str) -> str:
    port = ENV.get("DB_PORT") or "55433"
    return make_conninfo(host="127.0.0.1", port=port, user=user, password=ENV[key], dbname=database)


def assign_tenants() -> tuple[list[str], list[int]]:
    rng = np.random.default_rng(0)
    tenants = np.repeat(list(TENANTS), list(TENANTS.values()))
    return rng.permutation(tenants).tolist(), rng.integers(1, 5, len(tenants)).tolist()


def load(corpus: Any, texts: list[str], tenants: list[str], roles: list[int]) -> None:
    with psycopg.connect(dsn("postgres", "POSTGRES_PASSWORD", "postgres"), autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS rbac_bench WITH (FORCE)")
        conn.execute("CREATE DATABASE rbac_bench")
    with psycopg.connect(dsn("postgres", "POSTGRES_PASSWORD", "rbac_bench"), autocommit=True) as conn:
        conn.execute((HERE.parent / "db" / "01_schema.sql").read_text())
        conn.execute("DROP INDEX chunks_embedding_idx")  # rebuilt after loading, which is much faster
        for tenant in TENANTS:
            conn.execute("SELECT add_tenant(%s)", (tenant,))
        copy_sql = "COPY chunks (tenant_id, min_role, doc_id, content, embedding) FROM STDIN"
        with conn.cursor() as cur, cur.copy(copy_sql) as copy:
            for i, (tenant, role, text) in enumerate(zip(tenants, roles, texts, strict=True)):
                copy.write_row((tenant, role, str(i), text.replace("\x00", ""), to_vector(corpus[i].tolist())))
        conn.execute("SET max_parallel_maintenance_workers = 7")
        conn.execute("CREATE INDEX chunks_embedding_idx ON chunks USING hnsw (embedding vector_cosine_ops)")
        conn.execute("CREATE SCHEMA shared")
        conn.execute("CREATE TABLE shared.chunks (LIKE chunks INCLUDING STORAGE)")
        # in the original random order: COPY into partitions does not change the ids
        conn.execute("INSERT INTO shared.chunks SELECT * FROM chunks ORDER BY id")
        conn.execute("CREATE INDEX ON shared.chunks (tenant_id, min_role)")
        conn.execute("CREATE INDEX ON shared.chunks USING hnsw (embedding vector_cosine_ops)")
        conn.execute("ALTER TABLE shared.chunks ENABLE ROW LEVEL SECURITY")
        policy = "SELECT pg_get_expr(polqual, polrelid) FROM pg_policy WHERE polname = 'chunks_access'"
        row = conn.execute(policy).fetchone()
        assert row is not None
        conn.execute(f"CREATE POLICY chunks_access ON shared.chunks TO rbac_app USING ({row[0]})")
        conn.execute("GRANT USAGE ON SCHEMA shared TO rbac_app")
        conn.execute("GRANT SELECT ON shared.chunks TO rbac_app")
        conn.execute("VACUUM ANALYZE")


def principal(caller: tuple[str, int]) -> Principal:
    return Principal(sub="bench", tenant_id=caller[0], role_level=caller[1], iat=0, exp=1)


def begin(conn: Connection[Any], caller: tuple[str, int] | None) -> None:
    if caller is None:
        conn.execute("SELECT set_config('hnsw.ef_search', '100', true)")
    else:
        conn.execute(CONTEXT_SQL, (caller[0], str(caller[1])))


def run_search(
    conn: Connection[Any], name: str, caller: tuple[str, int] | None, vector: list[float]
) -> tuple[list[dict[str, Any]], float]:
    """Return the rows and the seconds spent forcing a strategy, which do not count."""
    params = {"vector": to_vector(vector), "top_k": TOP_K}
    if caller is None:
        return conn.execute(UNFILTERED_SQL, params).fetchall(), 0.0
    settings = STRATEGIES[name][1]
    if settings is None:
        return search_in(conn, principal(caller), vector, TOP_K), 0.0
    started = time.perf_counter()
    for key, value in settings.items():
        conn.execute("SELECT set_config(%s, %s, true)", (key, value))
    forcing = time.perf_counter() - started
    return conn.execute(SEARCH_SQL, params | {"tenant_id": caller[0], "role_level": caller[1]}).fetchall(), forcing


def timed(
    conn: Connection[Any], name: str, caller: tuple[str, int] | None, vector: list[float]
) -> tuple[float, list[dict[str, Any]]]:
    """Client-observed time of one request: BEGIN, identity, search, COMMIT."""
    started = time.perf_counter()
    with conn.transaction():
        begin(conn, caller)
        rows, forcing = run_search(conn, name, caller, vector)
    return (time.perf_counter() - started - forcing) * 1000, rows


def plan_of(conn: Connection[Any], name: str, caller: tuple[str, int], vector: list[float]) -> str:
    with conn.transaction():
        begin(conn, caller)
        run_search(conn, name, caller, vector)  # leaves its planner settings in place
        params = {
            "vector": to_vector(vector), "top_k": TOP_K, "tenant_id": caller[0], "role_level": caller[1]
        }
        lines = [row["QUERY PLAN"] for row in conn.execute("EXPLAIN (COSTS OFF) " + SEARCH_SQL, params)]
    return "; ".join(dict.fromkeys(line.strip(" ->") for line in lines if "Scan" in line))


def percentiles(samples: list[float]) -> dict[str, float]:
    return {f"p{p}_ms": round(float(np.percentile(samples, p)), 2) for p in (50, 95, 99)}


def main() -> None:
    corpus = np.load(HERE / "cache" / "corpus.npy")
    queries = np.load(HERE / "cache" / "queries.npy")
    texts = json.loads((HERE / "cache" / "corpus.json").read_text(encoding="utf-8"))
    query_texts = json.loads((HERE / "cache" / "queries.json").read_text(encoding="utf-8"))
    tenants, roles = assign_tenants()
    started = time.perf_counter()
    load(corpus, texts, tenants, roles)
    print(f"loaded and indexed in {time.perf_counter() - started:.0f}s", flush=True)

    # Ground truth from NumPy, not PostgreSQL: the 10th best permitted score, allowing for ties and rounding.
    similarity = queries @ corpus.T
    owner, level = np.array(tenants), np.array(roles)
    allowed = {caller: (owner == caller[0]) & (level <= caller[1]) for caller in CALLERS}
    assert all(mask.sum() >= TOP_K for mask in allowed.values())

    def cutoffs(scores: Any) -> Any:
        return np.partition(scores, -TOP_K, axis=1)[:, -TOP_K] - 1e-5

    cutoff = {caller: cutoffs(similarity[:, mask]) for caller, mask in allowed.items()}
    cutoff_all = cutoffs(similarity)

    def connect(user: str, key: str, schema: str) -> Connection[Any]:
        return psycopg.connect(
            dsn(user, key, "rbac_bench"), options=f"-c search_path={schema},public",
            autocommit=True, prepare_threshold=None, row_factory=dict_row,
        )

    apps = {schema: connect("rbac_app", "APP_DB_PASSWORD", schema) for schema in ("public", "shared")}
    admin = connect("postgres", "POSTGRES_PASSWORD", "shared")  # the baseline searches the index over all chunks

    # The baseline is measured twice. The gap between two identical cells is the noise of this machine.
    Cell = tuple[str, tuple[str, int] | None]
    cells: list[Cell] = [("unfiltered", None), ("unfiltered_again", None)]
    cells += [(name, caller) for caller in CALLERS for name in STRATEGIES]
    latency: dict[Cell, list[float]] = {cell: [] for cell in cells}
    recall: dict[Cell, list[float]] = {cell: [] for cell in cells}
    complete: dict[Cell, int] = dict.fromkeys(cells, 0)
    round_trip: list[float] = []
    leaked = 0

    order = random.Random(0)
    for repeat in range(REPEATS + 1):  # pass 0 only warms the cache
        for q, vector in enumerate(queries.tolist() if repeat else queries[:50].tolist()):
            order.shuffle(cells)  # so a slow moment on the machine is shared by every cell
            for cell in cells:
                name, caller = cell
                elapsed, rows = timed(
                    admin if caller is None else apps[STRATEGIES[name][0]], name, caller, vector
                )
                if repeat == 0:
                    continue
                docs = [int(row["doc_id"]) for row in rows]
                bar = cutoff_all[q] if caller is None else cutoff[caller][q]
                latency[cell].append(elapsed)
                recall[cell].append(sum(similarity[q, d] >= bar for d in docs) / TOP_K)
                complete[cell] += len(docs) == TOP_K
                if caller is not None:
                    leaked += sum(not allowed[caller][d] for d in docs)
            tick = time.perf_counter()
            apps["public"].execute("SELECT 1").fetchall()
            round_trip.append((time.perf_counter() - tick) * 1000)
        print(f"pass {repeat} of {REPEATS} done, {time.perf_counter() - started:.0f}s", flush=True)

    embed = load_embedder(Settings.model_fields["model_name"].default)
    embedding = []
    for text in query_texts:
        tick = time.perf_counter()
        embed([text])
        embedding.append((time.perf_counter() - tick) * 1000)

    def measured(cell: Cell) -> dict[str, Any]:
        per_query = np.array(recall[cell]).reshape(REPEATS, -1).mean(axis=0)
        resampled = np.random.default_rng(0).choice(per_query, (2000, len(per_query))).mean(axis=1)
        return {
            "recall_at_10": round(float(per_query.mean()), 4),
            "recall_95pct_interval": [round(float(x), 4) for x in np.percentile(resampled, [2.5, 97.5])],
            "full_result_pct": round(100 * complete[cell] / len(latency[cell]), 1),
            **percentiles(latency[cell]),
        }

    base, again = measured(("unfiltered", None)), measured(("unfiltered_again", None))
    noise = round(abs(base["p95_ms"] - again["p95_ms"]), 2)
    results: list[dict[str, Any]] = []
    for caller in CALLERS:
        for name in STRATEGIES:
            stats = measured((name, caller))
            permitted = int(allowed[caller].sum())
            results.append(
                {
                    "strategy": name, "tenant": caller[0], "role": caller[1],
                    "permitted_rows": permitted, "permitted_pct": round(100 * permitted / len(texts), 3),
                    **stats,
                    "p95_overhead_ms": round(stats["p95_ms"] - base["p95_ms"], 2),
                    "plan": plan_of(apps[STRATEGIES[name][0]], name, caller, queries[0].tolist()),
                }
            )
    version = admin.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchall()
    shipped = [r for r in results if r["strategy"] == "shipped"]
    report = {
        "environment": {
            "machine": platform.processor(),
            "postgres": admin.info.parameter_status("server_version"),
            "pgvector": version[0]["extversion"],
            "chunks": len(texts), "queries": len(queries), "repeats": REPEATS,
        },
        "p95_noise_ms": noise,
        "round_trip": percentiles(round_trip),
        "query_embedding": percentiles(embedding),
        "unfiltered": base,
        "leaked_rows": int(leaked),
        "targets": {
            "M5_recall": all(r["recall_at_10"] >= 0.95 for r in shipped),
            "M6_full_results": all(r["full_result_pct"] == 100 for r in shipped),
            "M7_overhead": all(r["p95_overhead_ms"] <= 10 for r in shipped) if noise <= 5 else "inconclusive",
        },
        "results": results,
    }
    (HERE / "results.json").write_text(json.dumps(report, indent=2) + "\n", newline="\n")
    print(json.dumps({k: v for k, v in report.items() if k != "results"}, indent=1))
    for r in results:
        print(
            f"{r['permitted_rows']:>6} {r['strategy']:<25} recall {r['recall_at_10']:.3f} "
            f"full {r['full_result_pct']:>5}% "
            f"p50 {r['p50_ms']:>6} p95 {r['p95_ms']:>6} p99 {r['p99_ms']:>6}  {r['plan']}"
        )


if __name__ == "__main__":
    main()
