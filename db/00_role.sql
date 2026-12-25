-- The API logs in as this role. It owns nothing and cannot bypass row-level security.
\getenv app_password APP_DB_PASSWORD
CREATE ROLE rbac_app LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD :'app_password';
