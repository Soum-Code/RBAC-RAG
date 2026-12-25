import time

import psycopg
import pytest

from rbac_rag.retrieval import CONTEXT_SQL
from tests.attacks import SEARCH, bearer, token
from tests.conftest import DOCS_PER_LEVEL, make_client, text_of

# 2 tenants x (own level or any level below) = 20 permitted combinations
PERMITTED = [
    (tenant, caller, level)
    for tenant in ("acme", "globex")
    for caller in range(1, 5)
    for level in range(1, caller + 1)
]


def test_there_are_20_permitted_cases():
    assert len(PERMITTED) == 20


@pytest.mark.parametrize(("tenant", "caller", "level"), PERMITTED)
def test_permitted_chunk_is_the_top_hit(client, tenant, caller, level):
    body = {"query": text_of(tenant, level, 7)}
    response = client.post(SEARCH, headers=bearer(token(tenant, caller)), json=body)
    assert response.status_code == 200
    hits = response.json()["hits"]
    assert hits[0]["content"] == body["query"]
    assert len(hits) == 10


def test_ingest_then_search_respects_tenant_and_role(client, database):
    body = {"doc_id": "d1", "chunks": [{"content": "initech merger plan", "min_role": 3}]}
    created = client.post("/v1/documents", headers=bearer(token("initech", 3)), json=body)
    assert (created.status_code, created.json()) == (201, {"inserted": 1})

    def found(tenant, level):
        query = {"query": "initech merger plan", "top_k": 50}
        hits = client.post(SEARCH, headers=bearer(token(tenant, level)), json=query).json()["hits"]
        return "initech merger plan" in [hit["content"] for hit in hits]

    assert found("initech", 3) and found("initech", 4)
    assert not found("initech", 2) and not found("acme", 4)
    with psycopg.connect(database.admin) as conn:
        conn.execute("DELETE FROM chunks WHERE doc_id = 'd1'")


@pytest.mark.parametrize(
    ("chunk", "extra", "status"),
    [
        ({"content": "x", "min_role": 3}, {}, 403),  # above the caller's own level
        ({"content": "x"}, {}, 422),  # unlabelled
        ({"content": "x", "min_role": 9}, {}, 422),
        ({"content": "x", "min_role": True}, {}, 422),
        ({"content": "x", "min_role": 1}, {"tenant_id": "globex"}, 422),
    ],
)
def test_bad_ingest_is_rejected(client, chunk, extra, status):
    body = {"doc_id": "bad", "chunks": [chunk]} | extra
    assert client.post("/v1/documents", headers=bearer(token("acme", 2)), json=body).status_code == status


def test_database_denies_without_the_api(database):
    with psycopg.connect(database.app, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM chunks").fetchone()[0] == 0
        with conn.transaction():
            conn.execute(CONTEXT_SQL, ("acme", "2"))
            assert conn.execute("SELECT count(*) FROM chunks").fetchone()[0] == 2 * DOCS_PER_LEVEL
        # identity ends with the transaction
        assert conn.execute("SELECT count(*) FROM chunks").fetchone()[0] == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            conn.execute(CONTEXT_SQL, ("acme", "2"))
            conn.execute(
                "INSERT INTO chunks (tenant_id, min_role, doc_id, content, embedding)"
                " SELECT 'globex', 1, 'x', 'x', array_fill(0.1, ARRAY[384])::vector"
            )


def test_health(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_dead_connections_are_replaced(database):
    with make_client(database.app) as client:
        assert client.get("/healthz").status_code == 200
        with psycopg.connect(database.admin, autocommit=True) as conn:
            conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'rbac_app'")
        assert client.get("/healthz").status_code == 200


def test_unreachable_database_is_a_quick_503(database):
    with make_client(database.app.replace("55433", "1").replace("5432", "1")) as client:
        started = time.monotonic()
        assert client.get("/healthz").status_code == 503
        assert time.monotonic() - started < 10
