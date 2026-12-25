"""Turn a bearer token into a verified identity. Nothing else in the API decides who the caller is."""

import logging
from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from rbac_rag.config import Settings

ALGORITHM = "HS256"
MAX_TOKEN_SECONDS = 900
log = logging.getLogger("rbac_rag")


class Principal(BaseModel):
    # strict: "4" and true are not role levels
    model_config = ConfigDict(strict=True, frozen=True)

    sub: str = Field(min_length=1)
    tenant_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")
    role_level: int = Field(ge=1, le=4)
    iat: int
    exp: int


def decode_token(token: str, settings: Settings) -> Principal:
    claims = jwt.decode(
        token,
        settings.jwt_secret.get_secret_value(),
        algorithms=[ALGORITHM],
        audience=settings.jwt_audience,
        issuer=settings.jwt_issuer,
        options={"require": ["exp", "iat", "sub", "aud", "iss"]},
    )
    principal = Principal.model_validate(claims)
    if principal.exp - principal.iat > MAX_TOKEN_SECONDS:
        raise jwt.InvalidTokenError("token lifetime is too long")
    return principal


bearer = HTTPBearer(auto_error=False)


def current_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Principal:
    if credentials is not None:
        try:
            return decode_token(credentials.credentials, request.app.state.settings)
        except (jwt.InvalidTokenError, ValidationError) as error:
            client = request.client.host if request.client else None
            log.warning("token rejected", extra={"fields": {"reason": type(error).__name__, "client": client}})
    raise HTTPException(401, "invalid or missing token", headers={"WWW-Authenticate": "Bearer"})
