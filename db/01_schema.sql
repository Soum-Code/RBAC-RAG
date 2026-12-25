CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE chunks (
    id        bigint GENERATED ALWAYS AS IDENTITY,
    tenant_id text     NOT NULL CHECK (tenant_id <> ''),
    min_role  smallint NOT NULL CHECK (min_role BETWEEN 1 AND 4),
    doc_id    text     NOT NULL,
    content   text     NOT NULL,
    -- PLAIN keeps the vector in the row. By default PostgreSQL moves it out of rows over 2 kB, which slows exact search.
    embedding vector(384) STORAGE PLAIN NOT NULL,
    PRIMARY KEY (tenant_id, id)
) PARTITION BY LIST (tenant_id);

CREATE INDEX chunks_access_idx ON chunks (tenant_id, min_role);
-- A retried upload adds no copies. min_role is included so a conflict never reveals a chunk the caller cannot read.
CREATE UNIQUE INDEX chunks_unique_idx ON chunks (tenant_id, doc_id, min_role, md5(content));
CREATE INDEX chunks_embedding_idx ON chunks USING hnsw (embedding vector_cosine_ops);

-- Unset or empty settings become NULL, so a connection without an identity sees nothing.
ALTER TABLE chunks ENABLE ROW LEVEL SECURITY;
CREATE POLICY chunks_access ON chunks TO rbac_app
    USING (
        tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
        AND min_role <= NULLIF(current_setting('app.role_level', true), '')::smallint
    );

GRANT SELECT, INSERT ON chunks TO rbac_app;

-- Gives a tenant its own partition, with its own HNSW index. The API calls it before storing a document: it does not
-- own the table, so it cannot create partitions itself, and it has no rights on a partition directly.
CREATE FUNCTION add_tenant(tenant text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    partition text := 'chunks_' || md5(tenant);  -- a 63-character tenant would not fit in a table name
BEGIN
    IF to_regclass(partition) IS NULL THEN
        -- Two first uploads at once: the second one waits. Reads and inserts do not wait for this lock, but they would
        -- for CREATE TABLE ... PARTITION OF, so the table is created on its own and then attached.
        LOCK TABLE chunks IN SHARE UPDATE EXCLUSIVE MODE;
        IF to_regclass(partition) IS NULL THEN
            EXECUTE format('CREATE TABLE %I (LIKE chunks INCLUDING CONSTRAINTS INCLUDING STORAGE)', partition);
            EXECUTE format('ALTER TABLE chunks ATTACH PARTITION %I FOR VALUES IN (%L)', partition, tenant);
        END IF;
    END IF;
END $$;
REVOKE EXECUTE ON FUNCTION add_tenant(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION add_tenant(text) TO rbac_app;
