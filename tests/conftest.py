import hashlib
import math
import os
import random
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import psycopg
import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from rbac_rag.config import Settings
from rbac_rag.main import create_app
from rbac_rag.retrieval import to_vector

ROOT = Path(__file__).parent.parent
ENV = {**dotenv_values(ROOT / ".env"), **os.environ}
SECRET = "test-secret-0123456789abcdef-0123456789abcdef-0123456789abcdef"
TENANTS = ("acme", "globex", "initech")
DOCS_PER_LEVEL = 25


def fake_embed(texts: list[str]) -> list[list[float]]:
    """Same text, same vector. Querying with a forbidden chunk's exact text makes it the nearest neighbour."""
    vectors = []
    for text in texts:
        rng = random.Random(hashlib.sha256(text.encode()).digest())
        raw = [rng.gauss(0, 1) for _ in range(384)]
        norm = math.sqrt(sum(x * x for x in raw))
        vectors.append([x / norm for x in raw])
    return vectors


def text_of(tenant: str, level: int, number: int = 0) -> str:
    return f"{tenant} level {level} document {number}"


def dsn(user: str, password_key: str, database: str) -> str:
    port = ENV.get("DB_PORT", "55433")
    return make_conninfo(host="127.0.0.1", port=port, user=user, password=ENV[password_key], dbname=database)


@dataclass(frozen=True)
class Database:
    app: str  # the API's restricted role
    admin: str  # superuser: bypasses row-level security
    owners: dict[int, tuple[str, int]]  # chunk id -> (tenant, min_role)


@pytest.fixture(scope="session")
def database() -> Iterator[Database]:
    name = f"rbac_test_{os.getpid()}"
    with psycopg.connect(dsn("postgres", "POSTGRES_PASSWORD", "postgres"), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {name}")
        conn.execute(f"CREATE DATABASE {name}")
    admin = dsn("postgres", "POSTGRES_PASSWORD", name)
    owners = {}
    with psycopg.connect(admin) as conn:
        conn.execute((ROOT / "db" / "01_schema.sql").read_text())
        for tenant in TENANTS:
            conn.execute("SELECT add_tenant(%s)", (tenant,))
            for level in range(1, 5):
                for number in range(DOCS_PER_LEVEL):
                    text = text_of(tenant, level, number)
                    row = conn.execute(
                        "INSERT INTO chunks (tenant_id, min_role, doc_id, content, embedding)"
                        " VALUES (%s, %s, 'seed', %s, %s::vector) RETURNING id",
                        (tenant, level, text, to_vector(fake_embed([text])[0])),
                    ).fetchone()
                    owners[row[0]] = (tenant, level)
    yield Database(dsn("rbac_app", "APP_DB_PASSWORD", name), admin, owners)
    with psycopg.connect(dsn("postgres", "POSTGRES_PASSWORD", "postgres"), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE {name} WITH (FORCE)")


def make_client(database_url: str) -> TestClient:
    # one connection, so every request reuses the one before it
    settings = Settings(database_url=database_url, jwt_secret=SECRET, pool_size=1)
    return TestClient(create_app(settings, fake_embed), raise_server_exceptions=False)


@pytest.fixture(scope="session")
def client(database: Database) -> Iterator[TestClient]:
    with make_client(database.app) as test_client:
        yield test_client
