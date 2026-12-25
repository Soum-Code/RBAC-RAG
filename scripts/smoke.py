"""Check a running API with the real model: docker compose exec api python scripts/smoke.py"""

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any

import jwt

PLAN = "Acme will acquire Globex in March."
QUESTION = {"query": "Which company are we buying?"}


def call(path: str, tenant: str, role: int, body: dict[str, Any]) -> tuple[int, Any]:
    now = int(time.time())
    claims = {"sub": "smoke", "tenant_id": tenant, "role_level": role, "iss": "rbac-rag", "aud": "rbac-rag-api"}
    token = jwt.encode(claims | {"iat": now, "exp": now + 60}, os.environ["JWT_SECRET"], algorithm="HS256")
    request = urllib.request.Request(  # noqa: S310
        f"http://127.0.0.1:8000{path}",
        json.dumps(body).encode(),
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request) as response:  # noqa: S310
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def sees_secret(tenant: str, role: int) -> bool:
    status, body = call("/v1/search", tenant, role, QUESTION)
    if status != 200:
        raise SystemExit(f"search failed: {status} {body}")
    return PLAN in [hit["content"] for hit in body["hits"]]


def main() -> None:
    chunks = [{"content": PLAN, "min_role": 4}, {"content": "The office closes at 6 pm.", "min_role": 1}]
    long_text = {"doc_id": "long", "chunks": [{"content": "word " * 700, "min_role": 1}]}
    document = {"doc_id": "plan", "chunks": chunks}
    checks = {
        "executive can add a document": call("/v1/documents", "acme", 4, document)[0] == 201,
        "executive finds the secret": sees_secret("acme", 4),
        "employee does not": not sees_secret("acme", 1),
        "another tenant does not": not sees_secret("globex", 4),
        "text past the model's limit is refused": call("/v1/documents", "acme", 4, long_text)[0] == 422,
    }
    for name, passed in checks.items():
        print("PASS" if passed else "FAIL", name)
    if not all(checks.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
