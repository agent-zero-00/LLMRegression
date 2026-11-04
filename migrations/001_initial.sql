CREATE SCHEMA IF NOT EXISTS llmregression;
CREATE TABLE llmregression.runs (
    run_id text PRIMARY KEY,
    provider text NOT NULL CHECK (provider IN ('gemini', 'openrouter', 'openai')),
    model text NOT NULL,
    captured_at timestamptz NOT NULL,
    suite_sha256 text NOT NULL CHECK (length(suite_sha256) = 64),
    case_count integer NOT NULL CHECK (case_count > 0),
    max_output_tokens integer NOT NULL CHECK (max_output_tokens > 0),
    manifest_sha256 text NOT NULL CHECK (length(manifest_sha256) = 64),
    summary jsonb NOT NULL,
    imported_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX runs_time ON llmregression.runs (captured_at DESC);
CREATE INDEX runs_provider_model ON llmregression.runs (provider, model);
CREATE TABLE llmregression.cases (
    run_id text NOT NULL REFERENCES llmregression.runs(run_id),
    case_id text NOT NULL,
    position integer NOT NULL CHECK (position >= 0),
    prompt text NOT NULL,
    expected jsonb NOT NULL,
    change text NOT NULL,
    PRIMARY KEY (run_id, case_id),
    UNIQUE (run_id, position)
);
CREATE TABLE llmregression.responses (
    run_id text NOT NULL,
    case_id text NOT NULL,
    version text NOT NULL CHECK (version IN ('baseline', 'candidate')),
    output text NOT NULL,
    passed boolean NOT NULL,
    reason text,
    response_id text NOT NULL,
    latency_ms double precision NOT NULL CHECK (latency_ms >= 0 AND latency_ms < 'Infinity'::float8),
    usage jsonb NOT NULL,
    PRIMARY KEY (run_id, case_id, version),
    FOREIGN KEY (run_id, case_id) REFERENCES llmregression.cases(run_id, case_id),
    UNIQUE (run_id, response_id)
);
CREATE TABLE llmregression.artifacts (
    run_id text NOT NULL REFERENCES llmregression.runs(run_id),
    name text NOT NULL,
    content bytea NOT NULL,
    sha256 text NOT NULL CHECK (sha256 = encode(sha256(content), 'hex')),
    PRIMARY KEY (run_id, name)
);
CREATE TABLE llmregression.attempts (
    run_id text PRIMARY KEY,
    request jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('running', 'passed', 'gate_failed', 'error')),
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    error text
);
CREATE FUNCTION llmregression.reject_evidence_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Captured evidence is immutable; use a new run identifier';
END;
$$;
CREATE TRIGGER immutable_runs BEFORE UPDATE OR DELETE ON llmregression.runs
FOR EACH ROW EXECUTE FUNCTION llmregression.reject_evidence_change();
CREATE TRIGGER immutable_cases BEFORE UPDATE OR DELETE ON llmregression.cases
FOR EACH ROW EXECUTE FUNCTION llmregression.reject_evidence_change();
CREATE TRIGGER immutable_responses BEFORE UPDATE OR DELETE ON llmregression.responses
FOR EACH ROW EXECUTE FUNCTION llmregression.reject_evidence_change();
CREATE TRIGGER immutable_artifacts BEFORE UPDATE OR DELETE ON llmregression.artifacts
FOR EACH ROW EXECUTE FUNCTION llmregression.reject_evidence_change();
