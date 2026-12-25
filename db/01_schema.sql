CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE chunks (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id text     NOT NULL CHECK (tenant_id <> ''),
    min_role  smallint NOT NULL CHECK (min_role BETWEEN 1 AND 4),
    doc_id    text     NOT NULL,
    content   text     NOT NULL,
    embedding vector(384) NOT NULL
);

CREATE INDEX chunks_access_idx ON chunks (tenant_id, min_role);
CREATE INDEX chunks_embedding_idx ON chunks USING hnsw (embedding vector_cosine_ops);

-- Unset or empty settings become NULL, so a connection without an identity sees nothing.
ALTER TABLE chunks ENABLE ROW LEVEL SECURITY;
CREATE POLICY chunks_access ON chunks TO rbac_app
    USING (
        tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
        AND min_role <= NULLIF(current_setting('app.role_level', true), '')::smallint
    );

GRANT SELECT, INSERT ON chunks TO rbac_app;
