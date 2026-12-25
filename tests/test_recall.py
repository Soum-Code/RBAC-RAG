"""A role that became rare since the last ANALYZE: HNSW alone returns too few chunks, with no error."""

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

from rbac_rag import retrieval
from rbac_rag.retrieval import CONTEXT_SQL, SEARCH_SQL, to_vector
from tests.attacks import SEARCH, bearer, token
from tests.conftest import fake_embed, make_client

QUERY = "anything"
ROWS, READABLE = 6_000, 10  # one index scan reads about 2,400 rows, so it will not find all 10


@pytest.fixture(scope="module")
def expected(database):
    """A tenant whose 6,000 chunks were all level 1 when PostgreSQL last looked. Then all but 10 moved to level 4.

    PostgreSQL still expects every chunk to be readable and picks HNSW. Returns the 10 closest readable ids.
    """
    with psycopg.connect(database.admin, autocommit=True) as conn:
        conn.execute("DROP INDEX chunks_embedding_idx")  # building it afterwards is faster
        conn.execute("SELECT add_tenant('skewed')")
        partition = conn.execute("SELECT 'chunks_' || md5('skewed')").fetchone()[0]
        conn.execute(f"ALTER TABLE {partition} SET (autovacuum_enabled = false)")  # keeps the old statistics
        conn.execute(
            "INSERT INTO chunks (tenant_id, min_role, doc_id, content, embedding)"
            " SELECT 'skewed', 1, g, 'chunk ' || g,"
            " (SELECT array_agg(random() - 0.5) FROM generate_series(1, 384) WHERE g > 0)::vector"
            " FROM generate_series(1, %s) AS g",
            (ROWS,),
        )
        conn.execute("ANALYZE chunks")
        # every 600th chunk stays readable; first in the index, they would be hubs that HNSW finds by luck
        conn.execute(
            "UPDATE chunks SET min_role = CASE WHEN doc_id::int %% %s = 0 THEN 1 ELSE 4 END WHERE tenant_id = 'skewed'",
            (ROWS // READABLE,),
        )
        conn.execute("CREATE INDEX chunks_embedding_idx ON chunks USING hnsw (embedding vector_cosine_ops)")
        # a small scan budget stands in for a table far larger than the default budget of 20,000
        conn.execute(f"ALTER DATABASE {conninfo_to_dict(database.admin)['dbname']} SET hnsw.max_scan_tuples = 500")
        rows = conn.execute(
            "SELECT id FROM chunks WHERE tenant_id = 'skewed' AND min_role = 1 ORDER BY (embedding <=> %s::vector) + 0"
            " LIMIT 10",
            (to_vector(fake_embed([QUERY])[0]),),
        ).fetchall()
    return [row[0] for row in rows]


def test_the_index_alone_comes_up_short(database, expected):
    vector = to_vector(fake_embed([QUERY])[0])
    with psycopg.connect(database.app) as conn:
        conn.execute(CONTEXT_SQL, ("skewed", "1"))
        params = {"vector": vector, "tenant_id": "skewed", "role_level": 1, "top_k": 10}
        assert len(conn.execute(SEARCH_SQL, params).fetchall()) < 10


@pytest.mark.parametrize("exact_limit", [retrieval.EXACT_LIMIT, 0], ids=["counted", "fallback"])
def test_search_returns_the_true_nearest_chunks(monkeypatch, database, expected, exact_limit):
    monkeypatch.setattr(retrieval, "EXACT_LIMIT", exact_limit)
    with make_client(database.app) as client:
        body = {"query": QUERY, "top_k": 10}
        hits = client.post(SEARCH, headers=bearer(token("skewed", 1)), json=body).json()["hits"]
    assert [hit["id"] for hit in hits] == expected
