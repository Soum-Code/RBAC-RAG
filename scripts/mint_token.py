"""Print a development token. Usage: python scripts/mint_token.py <tenant_id> <role_level>"""

import os
import sys
import time

import jwt


def main() -> None:
    now = int(time.time())
    claims = {
        "sub": "dev-user",
        "tenant_id": sys.argv[1],
        "role_level": int(sys.argv[2]),
        "iss": "rbac-rag",
        "aud": "rbac-rag-api",
        "iat": now,
        "exp": now + 900,
    }
    print(jwt.encode(claims, os.environ["JWT_SECRET"], algorithm="HS256"))


if __name__ == "__main__":
    main()
