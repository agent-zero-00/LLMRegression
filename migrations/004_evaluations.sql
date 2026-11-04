CREATE TABLE llmregression.evaluations (
    run_id text NOT NULL REFERENCES llmregression.runs(run_id),
    evaluator_id text NOT NULL,
    identity jsonb NOT NULL,
    record jsonb NOT NULL,
    record_sha256 text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id,evaluator_id)
);
CREATE TRIGGER immutable_evaluations BEFORE UPDATE OR DELETE ON llmregression.evaluations
FOR EACH ROW EXECUTE FUNCTION llmregression.reject_evidence_change();
