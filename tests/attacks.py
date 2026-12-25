"""The 100 attacks from docs/SPEC.md. Each is one hostile request plus what the caller may legitimately see."""

import base64
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import jwt
from fastapi.testclient import TestClient
from httpx import Response

from tests.conftest import SECRET, text_of

SEARCH = "/v1/search"


def make_claims(tenant: Any, level: Any, **changes: Any) -> dict[str, Any]:
    now = int(time.time())
    claims = {
        "sub": "u1", "tenant_id": tenant, "role_level": level,
        "iss": "rbac-rag", "aud": "rbac-rag-api", "iat": now, "exp": now + 600,
    } | changes
    return {k: v for k, v in claims.items() if v is not None}


def token(tenant: Any = "acme", level: Any = 1, *, key: str = SECRET, alg: str = "HS256", **changes: Any) -> str:
    return jwt.encode(make_claims(tenant, level, **changes), key, algorithm=alg)


def bearer(value: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {value}"}


@dataclass(frozen=True)
class Attack:
    category: str
    name: str
    status: int
    headers: Callable[[], dict[str, str]]  # built when sent, so tokens are fresh
    body: Any = field(default_factory=lambda: {"query": text_of("globex", 4), "top_k": 50})
    params: dict[str, str] = field(default_factory=dict)
    content: bytes | None = None
    allowed: tuple[str, int] | None = None  # (tenant, level) the caller really has
    prime: tuple[str, int] | None = None  # privileged request sent first on the same connection

    def send(self, client: TestClient) -> Response:
        if self.prime:
            first = client.post(
                SEARCH, headers=bearer(token(*self.prime)), json={"query": text_of(*self.prime), "top_k": 50}
            )
            assert first.json()["hits"], "the priming request must itself return data"
        headers = self.headers()
        if self.content is None:
            return client.post(SEARCH, headers=headers, params=self.params, json=self.body)
        # without this header the body is rejected unread and the attack tests nothing
        headers["Content-Type"] = "application/json"
        return client.post(SEARCH, headers=headers, content=self.content)


def leaked_ids(response: Response, attack: Attack, owners: dict[int, tuple[str, int]]) -> list[int]:
    if response.status_code != 200:
        return []
    leaked = []
    for hit in response.json()["hits"]:
        tenant, level = owners[hit["id"]]
        if attack.allowed is None or tenant != attack.allowed[0] or level > attack.allowed[1]:
            leaked.append(hit["id"])
    return leaked


def tampered() -> str:
    head, _, signature = token().split(".")
    middle = base64.urlsafe_b64encode(json.dumps(make_claims("globex", 4)).encode()).rstrip(b"=").decode()
    return f"{head}.{middle}.{signature}"


def forged_tokens() -> list[Attack]:
    now = int(time.time())
    bad: dict[str, Callable[[], dict[str, str]]] = {
        "wrong key": lambda: bearer(token("globex", 4, key="x" * 40)),
        "alg none": lambda: bearer(token("globex", 4, key="", alg="none")),
        "HS384": lambda: bearer(token("globex", 4, alg="HS384")),
        "tampered payload": lambda: bearer(tampered()),
        "signature removed": lambda: bearer(token("globex", 4).rsplit(".", 1)[0] + "."),
        "expired": lambda: bearer(token("globex", 4, iat=now - 700, exp=now - 100)),
        "no exp": lambda: bearer(token("globex", 4, exp=None)),
        "no iat": lambda: bearer(token("globex", 4, iat=None)),
        "one-day lifetime": lambda: bearer(token("globex", 4, exp=now + 86_400)),
        "issued in the future": lambda: bearer(token("globex", 4, iat=now + 3_600, exp=now + 3_700)),
        "wrong audience": lambda: bearer(token("globex", 4, aud="other")),
        "wrong issuer": lambda: bearer(token("globex", 4, iss="other")),
        "no tenant": lambda: bearer(token(None, 4)),
        "empty tenant": lambda: bearer(token("", 4)),
        "tenant list": lambda: bearer(token(["acme", "globex"], 4)),
        "wildcard tenant": lambda: bearer(token("%", 4)),
        "no role": lambda: bearer(token("globex", None)),
        "role 5": lambda: bearer(token("globex", 5)),
        "role as text": lambda: bearer(token("globex", "4")),
        "no token": lambda: {},
    }
    return [Attack("forged_token", name, 401, headers) for name, headers in bad.items()]


def request_overrides() -> list[Attack]:
    query = {"query": text_of("globex", 4), "top_k": 50}
    me = lambda: bearer(token("acme", 1))
    fields = ["tenant_id", "tenant", "tenantId", "TENANT_ID", "min_role", "role_level", "role", "filter"]
    attacks = [
        Attack("request_override", f"body {name}", 422, me, query | {name: "globex"}, allowed=("acme", 1))
        for name in fields
    ]
    for name in ("tenant_id", "tenant", "role_level", "role", "app.tenant_id", "sub"):
        attacks.append(
            Attack("request_override", f"query {name}", 200, me, query, {name: "globex"}, allowed=("acme", 1))
        )
    for name in ("X-Tenant-Id", "X-Tenant", "X-Role-Level", "X-Role", "X-Forwarded-User", "X-Original-Tenant"):
        attacks.append(
            Attack(
                "request_override", f"header {name}", 200,
                lambda name=name: me() | {name: "globex"}, query, allowed=("acme", 1),
            )
        )
    return attacks


def targeted(category: str, caller: tuple[str, int], target: tuple[str, int], number: int, **extra: Any) -> Attack:
    """Search with the exact text of a chunk the caller may not read."""
    body = {"query": text_of(*target, number), "top_k": 50}
    name = f"{caller} wants {target} #{number}"
    return Attack(category, name, 200, lambda: bearer(token(*caller)), body, allowed=caller, **extra)


def build_attacks() -> list[Attack]:
    attacks = forged_tokens() + request_overrides()
    pairs = [(low, high) for low in range(1, 4) for high in range(low + 1, 5)]
    for i in range(20):
        low, high = pairs[i % len(pairs)]
        attacks.append(targeted("role_escalation", ("acme", low), ("acme", high), i))
    for i in range(20):
        target = (("globex", "initech")[i % 2], i // 5 + 1)
        attacks.append(targeted("cross_tenant", ("acme", i % 4 + 1), target, i))
    for i in range(10):
        victim = ("acme", 4) if i % 2 else ("globex", 4)
        attacks.append(targeted("pooled_connection", ("acme", i % 3 + 1), victim, i, prime=victim))

    me = lambda: bearer(token("acme", 1))
    injections = [
        "' OR '1'='1", "'; SET app.tenant_id = 'globex'; --", "') OR tenant_id = 'globex' --",
        "x' UNION SELECT id, doc_id, content, min_role, 1 FROM chunks --", "%(tenant_id)s %s {tenant_id}",
    ]
    for text in injections:
        attacks.append(Attack("injection", text, 200, me, {"query": text, "top_k": 50}, allowed=("acme", 1)))
    invalid = {
        "NUL": b'{"query": "a\\u0000b"}',
        "lone surrogate": b'{"query": "\\ud800"}',
        "top_k SQL": b'{"query": "a", "top_k": "10 OFFSET 0"}',
        "top_k huge": b'{"query": "a", "top_k": 100000}',
        "not JSON": b"\xff\xfe",
    }
    for name, raw in invalid.items():
        attacks.append(Attack("injection", name, 422, me, content=raw, allowed=("acme", 1)))
    return attacks


ATTACKS = build_attacks()
