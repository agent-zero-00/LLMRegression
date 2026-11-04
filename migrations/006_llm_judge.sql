CREATE TABLE llmregression.judge_reviews (
    review_id text PRIMARY KEY,
    run_id text NOT NULL REFERENCES llmregression.runs(run_id),
    judge_model text NOT NULL,
    judge_digest text NOT NULL CHECK (judge_digest ~ '^[0-9a-f]{64}$'),
    verdict text NOT NULL CHECK (verdict IN ('ADVISORY_PASS','ADVISORY_FAIL','INCONCLUSIVE')),
    source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    record jsonb NOT NULL,
    record_sha256 text NOT NULL CHECK (record_sha256 ~ '^[0-9a-f]{64}$'),
    artifact bytea NOT NULL,
    artifact_sha256 text NOT NULL CHECK (artifact_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (record->>'release_gate_enabled' = 'false')
);
CREATE INDEX judge_reviews_source_date ON llmregression.judge_reviews(run_id,created_at DESC);
CREATE TRIGGER immutable_judge_reviews BEFORE UPDATE OR DELETE ON llmregression.judge_reviews
FOR EACH ROW EXECUTE FUNCTION llmregression.reject_evidence_change();

CREATE TABLE llmregression.judge_capture_ids (
    response_id text PRIMARY KEY,
    review_id text NOT NULL REFERENCES llmregression.judge_reviews(review_id),
    case_id text NOT NULL,
    orientation integer NOT NULL CHECK (orientation IN (0,1)),
    UNIQUE (review_id,case_id,orientation)
);
CREATE TRIGGER immutable_judge_capture_ids BEFORE UPDATE OR DELETE ON llmregression.judge_capture_ids
FOR EACH ROW EXECUTE FUNCTION llmregression.reject_evidence_change();
