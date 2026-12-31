BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';

DO $scope$
BEGIN
  IF current_user <> 'keycloak' OR current_database() <> 'keycloak' THEN
    RAISE EXCEPTION 'Issuer database bootstrap requires its exact existing maintenance scope';
  END IF;
END;
$scope$;

\getenv service_password PHAROS_KEYCLOAK_APPLICATION_PASSWORD
SELECT format('CREATE ROLE keycloak_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %L', :'service_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'keycloak_app')
\gexec

DO $privileges$
BEGIN
  IF NOT EXISTS (
    SELECT FROM pg_roles WHERE rolname = 'keycloak_app' AND rolcanlogin
      AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole
      AND NOT rolreplication AND NOT rolbypassrls
      AND NOT pg_has_role('keycloak_app', 'keycloak', 'MEMBER')
  ) THEN
    RAISE EXCEPTION 'The existing issuer application identity has unexpected privileges';
  END IF;
END;
$privileges$;

SELECT 'ALTER DATABASE keycloak OWNER TO keycloak_app'
WHERE (SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = 'keycloak') = 'keycloak'
\gexec
SELECT 'ALTER SCHEMA public OWNER TO keycloak_app'
WHERE (SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public') = 'keycloak'
\gexec
SELECT format('ALTER %s %I.%I OWNER TO keycloak_app',
              CASE c.relkind WHEN 'S' THEN 'SEQUENCE' WHEN 'v' THEN 'VIEW'
                WHEN 'm' THEN 'MATERIALIZED VIEW' WHEN 'f' THEN 'FOREIGN TABLE' ELSE 'TABLE' END,
              n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relowner = 'keycloak'::regrole
  AND c.relkind IN ('r', 'p', 'S', 'v', 'm', 'f')
ORDER BY CASE c.relkind WHEN 'S' THEN 1 ELSE 0 END, c.oid
\gexec
COMMIT;
