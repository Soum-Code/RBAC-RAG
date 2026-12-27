import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from rbac_rag.auth import Principal
from rbac_rag.config import Settings
from rbac_rag.main import MAX_BODY, MAX_UPLOADS, create_app
from rbac_rag.retrieval import CONTEXT_SQL, insert_chunks, make_pool
from tests.attacks import SEARCH, bearer, token
from tests.conftest import DOCS_PER_LEVEL, SECRET, fake_embed, make_client, text_of

# 2 tenants x (own level or any level below) = 20 permitted combinations
PERMITTED = [
    (tenant, caller, level)
    for tenant in ("acme", "globex")
    for caller in range(1, 5)
    for level in range(1, caller + 1)
]


@pytest.fixture(autouse=True)
def only_seed_chunks_remain(database):
    yield
    with psycopg.connect(database.admin) as conn:
        conn.execute("DELETE FROM chunks WHERE doc_id <> 'seed'")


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


def test_ingest_then_search_respects_tenant_and_role(client):
    body = {"doc_id": "d1", "chunks": [{"content": "initech merger plan", "min_role": 3}]}
    created = client.post("/v1/documents", headers=bearer(token("initech", 3)), json=body)
    assert (created.status_code, created.json()) == (201, {"inserted": 1})

    def found(tenant, level):
        query = {"query": "initech merger plan", "top_k": 50}
        hits = client.post(SEARCH, headers=bearer(token(tenant, level)), json=query).json()["hits"]
        return "initech merger plan" in [hit["content"] for hit in hits]

    assert found("initech", 3) and found("initech", 4)
    assert not found("initech", 2) and not found("acme", 4)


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


def test_a_repeated_upload_adds_nothing(client, database):
    def upload(level, content, min_role):
        body = {"doc_id": "retry", "chunks": [{"content": content, "min_role": min_role}]}
        return client.post("/v1/documents", headers=bearer(token("acme", level)), json=body).json()

    assert upload(4, "salaries", 4) == {"inserted": 1}
    assert upload(4, "salaries", 4) == {"inserted": 0}
    assert upload(4, "salaries v2", 4) == {"inserted": 1}
    # the same text at a level the caller can read is stored, so the reply does not reveal the level 4 copy
    assert upload(1, "salaries", 1) == {"inserted": 1}
    with psycopg.connect(database.admin) as conn:
        assert conn.execute("SELECT count(*) FROM chunks WHERE doc_id = 'retry'").fetchone()[0] == 3


def test_the_same_document_uploaded_twice_at_once(database):
    # in opposite order, each upload would hold chunks the other one waits for
    texts = [f"twin {i}" for i in range(100)]
    caller = Principal(sub="u1", tenant_id="twins", role_level=1, iat=0, exp=1)

    def upload(order):
        return insert_chunks(pool, caller, "twin", [(text, 1) for text in order], fake_embed(order))

    with make_pool(database.app, 2) as pool, ThreadPoolExecutor(2) as threads:
        assert sum(threads.map(upload, [texts, texts[::-1]])) == 100


def test_uploads_cannot_take_every_worker(database):
    started, finish = threading.Semaphore(0), threading.Event()

    def slow_embed(texts):
        started.release()
        finish.wait(10)
        return fake_embed(texts)

    settings = Settings(database_url=database.app, jwt_secret=SECRET, pool_size=1)
    body = {"doc_id": "slow", "chunks": [{"content": "slow", "min_role": 1}]}

    def upload():
        return client.post("/v1/documents", headers=bearer(token("slow", 1)), json=body)

    with TestClient(create_app(settings, slow_embed)) as client, ThreadPoolExecutor(MAX_UPLOADS) as threads:
        running = [threads.submit(upload) for _ in range(MAX_UPLOADS)]
        assert all(started.acquire(timeout=5) for _ in running)
        refused = upload()
        finish.set()
        assert refused.status_code == 503
        assert [r.result().status_code for r in running] == [201] * MAX_UPLOADS
        assert upload().status_code == 201  # the places are free again


def test_an_oversized_body_is_refused_without_a_token(client):
    response = client.post(SEARCH, content=b" " * (MAX_BODY + 1), headers={"Content-Type": "application/json"})
    assert response.status_code == 413


def test_the_largest_valid_upload_fits(client):
    # 100 chunks of 4,000 characters, each written as a 12-byte JSON escape
    chunks = [{"content": "\U0001f600" * 3_996 + f"{i:04}", "min_role": 1} for i in range(100)]
    body = {"doc_id": "big", "chunks": chunks}
    headers = bearer(token("acme", 1)) | {"Content-Type": "application/json"}
    response = client.post("/v1/documents", content=json.dumps(body), headers=headers)
    assert response.json() == {"inserted": 100}


def test_new_tenants_get_their_own_partition(client, database):
    # the longest names allowed, different only in the last character
    tenants = ["n" * 62 + "1", "n" * 62 + "2"]
    for tenant in tenants:
        caller = bearer(token(tenant, 1))
        assert client.post(SEARCH, headers=caller, json={"query": "hello"}).json() == {"hits": []}
        body = {"doc_id": "new", "chunks": [{"content": f"hello {tenant}", "min_role": 1}]}
        assert client.post("/v1/documents", headers=caller, json=body).status_code == 201
    for tenant in tenants:
        hits = client.post(SEARCH, headers=bearer(token(tenant, 1)), json={"query": "hello"}).json()["hits"]
        assert [hit["content"] for hit in hits] == [f"hello {tenant}"]
    with psycopg.connect(database.admin) as conn:
        assert conn.execute("SELECT count(DISTINCT tableoid) FROM chunks WHERE doc_id = 'new'").fetchone()[0] == 2


def test_first_uploads_at_the_same_time(database):
    def add(_):
        with psycopg.connect(database.app) as conn:
            conn.execute("SELECT add_tenant('rush')")

    with ThreadPoolExecutor(8) as threads:
        list(threads.map(add, range(16)))  # raises if any call failed


def test_a_new_tenant_does_not_wait_for_open_reads(database):
    # if it waited, every later search would queue behind it
    with psycopg.connect(database.admin) as reader, psycopg.connect(database.app) as conn:
        reader.execute("SELECT count(*) FROM chunks")  # its transaction stays open
        conn.execute("SET lock_timeout = '1s'")
        conn.execute("SELECT add_tenant('newcomer')")


def test_a_partition_cannot_be_read_directly(database):
    with psycopg.connect(database.app) as conn:
        conn.execute(CONTEXT_SQL, ("acme", "4"))
        partition = conn.execute("SELECT 'chunks_' || md5('acme')").fetchone()[0]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(f"SELECT 1 FROM {partition}")


def test_health(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_dead_connections_are_replaced(database):
    with make_client(database.app) as client:
        assert client.get("/healthz").status_code == 200
        with psycopg.connect(database.admin, autocommit=True) as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'rbac_app'"
                " AND datname = current_database()"
            )
        assert client.get("/healthz").status_code == 200


def test_unreachable_database_is_a_quick_503(database):
    with make_client(make_conninfo(database.app, port=1)) as client:
        started = time.monotonic()
        assert client.get("/healthz").status_code == 503
        assert time.monotonic() - started < 10
