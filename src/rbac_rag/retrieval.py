"""All SQL that touches chunks. Every statement runs with the caller's identity set for row-level security."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from rbac_rag.auth import Principal

SEARCH_SQL = """
SELECT id, doc_id, content, min_role, 1 - (embedding <=> %(vector)s::vector) AS score
FROM chunks
WHERE tenant_id = %(tenant_id)s AND min_role <= %(role_level)s
ORDER BY embedding <=> %(vector)s::vector
LIMIT %(top_k)s
"""

# Also sets up the search, which saves a round trip: no vector index when the count is small, and a wider index scan
# for a large page.
COUNT_SQL = """
SELECT set_config('enable_indexscan', CASE WHEN count(*) > %(exact_limit)s THEN 'on' ELSE 'off' END, true)
           AS index_scan,
       set_config('hnsw.ef_search', %(ef_search)s, true)
FROM (
    SELECT 1 FROM chunks WHERE tenant_id = %(tenant_id)s AND min_role <= %(role_level)s LIMIT %(exact_limit)s + 1
) AS sample
"""

# Up to this many permitted chunks, compare all of them. An HNSW scan would mostly visit forbidden neighbours and
# miss permitted ones, and the planner does not know a role is rare in a tenant until the partition is analyzed.
EXACT_LIMIT = 5000

INSERT_SQL = """
INSERT INTO chunks (tenant_id, min_role, doc_id, content, embedding)
VALUES (%s, %s, %s, %s, %s::vector)
ON CONFLICT DO NOTHING
"""

# true = local to the transaction, so nothing survives on a pooled connection
CONTEXT_SQL = """
SELECT set_config('app.tenant_id', %s, true),
       set_config('app.role_level', %s, true),
       set_config('hnsw.iterative_scan', 'strict_order', true),
       set_config('hnsw.ef_search', '100', true)
"""


def make_pool(database_url: str, size: int) -> ConnectionPool[Connection[Any]]:
    # prepare_threshold=None: a cached generic plan would ignore how large the caller's tenant is
    return ConnectionPool(
        database_url,
        min_size=1,
        max_size=size,
        open=False,
        timeout=3,
        check=ConnectionPool.check_connection,  # replaces connections that died, e.g. after a database restart
        kwargs={"prepare_threshold": None, "options": "-c statement_timeout=5000"},
    )


def to_vector(values: Sequence[float]) -> str:
    return "[" + ",".join(map(str, values)) + "]"


@contextmanager
def identity(pool: ConnectionPool[Connection[Any]], principal: Principal) -> Iterator[Connection[Any]]:
    with pool.connection() as conn, conn.transaction():
        conn.execute(CONTEXT_SQL, (principal.tenant_id, str(principal.role_level)))
        yield conn


def search(
    pool: ConnectionPool[Connection[Any]], principal: Principal, vector: Sequence[float], top_k: int
) -> list[dict[str, Any]]:
    with identity(pool, principal) as conn:
        return search_in(conn, principal, vector, top_k)


def search_in(
    conn: Connection[Any], principal: Principal, vector: Sequence[float], top_k: int
) -> list[dict[str, Any]]:
    """Search inside a transaction that already has its identity set."""
    params = {
        "vector": to_vector(vector),
        "tenant_id": principal.tenant_id,
        "role_level": principal.role_level,
        "top_k": top_k,
        "exact_limit": EXACT_LIMIT,
        "ef_search": str(max(100, 4 * top_k)),
    }
    with conn.cursor(row_factory=dict_row) as cur:
        index_scan = cur.execute(COUNT_SQL, params).fetchall()[0]["index_scan"]
        rows = cur.execute(SEARCH_SQL, params).fetchall()
        if index_scan == "off" or len(rows) == top_k:
            return rows
        # the index scan gave up before finding enough permitted chunks
        cur.execute("SET LOCAL enable_indexscan = off")
        return cur.execute(SEARCH_SQL, params).fetchall()


def insert_chunks(
    pool: ConnectionPool[Connection[Any]],
    principal: Principal,
    doc_id: str,
    chunks: Sequence[tuple[str, int]],
    vectors: Sequence[Sequence[float]],
) -> int:
    rows = [
        (principal.tenant_id, min_role, doc_id, content, to_vector(vector))
        # sorted: two uploads of the same chunks in a different order would deadlock on the unique index
        for (content, min_role), vector in sorted(zip(chunks, vectors, strict=True))
    ]
    with pool.connection() as conn:  # its own transaction, so other new tenants wait only briefly
        conn.execute("SELECT add_tenant(%s)", (principal.tenant_id,))
    with identity(pool, principal) as conn, conn.cursor() as cur:
        cur.executemany(INSERT_SQL, rows)
        return cur.rowcount  # a repeated upload adds nothing
