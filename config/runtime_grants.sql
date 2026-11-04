-- Run using a private administrator connection after db init.
-- The existing owner/migrator and all evidence remain intact.
BEGIN;
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='llmregression_runtime') THEN
    CREATE ROLE llmregression_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION;
  END IF;
END $$;
ALTER ROLE llmregression_runtime NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION;
DO $$ BEGIN
  IF EXISTS (SELECT FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.member WHERE r.rolname='llmregression_runtime') THEN
    RAISE EXCEPTION 'Runtime role has memberships; review and remove them before granting application access';
  END IF;
  IF EXISTS (SELECT FROM pg_namespace n JOIN pg_roles r ON n.nspowner=r.oid WHERE r.rolname='llmregression_runtime') OR
     EXISTS (SELECT FROM pg_class c JOIN pg_roles r ON c.relowner=r.oid WHERE r.rolname='llmregression_runtime') THEN
    RAISE EXCEPTION 'Runtime role owns objects; migrate ownership before using runtime grants';
  END IF;
END $$;
REVOKE ALL ON SCHEMA llmregression FROM llmregression_runtime;
REVOKE ALL ON ALL TABLES IN SCHEMA llmregression FROM llmregression_runtime;
GRANT USAGE ON SCHEMA llmregression TO llmregression_runtime;
GRANT SELECT ON ALL TABLES IN SCHEMA llmregression TO llmregression_runtime;
GRANT INSERT ON llmregression.runs, llmregression.cases, llmregression.responses,
    llmregression.artifacts, llmregression.capture_ids, llmregression.evaluations,
    llmregression.judge_reviews, llmregression.judge_capture_ids TO llmregression_runtime;
GRANT INSERT, UPDATE ON llmregression.attempts TO llmregression_runtime;
COMMIT;
