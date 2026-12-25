from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Read from environment variables. There are no defaults for secrets."""

    database_url: SecretStr
    jwt_secret: SecretStr = Field(min_length=32)
    jwt_issuer: str = "rbac-rag"
    jwt_audience: str = "rbac-rag-api"
    model_name: str = "sentence-transformers/all-MiniLM-L6-v2"
    pool_size: int = Field(default=10, ge=1)
