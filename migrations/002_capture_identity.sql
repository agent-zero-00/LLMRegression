CREATE TABLE llmregression.capture_ids (
    provider text NOT NULL,
    response_id text NOT NULL,
    run_id text NOT NULL REFERENCES llmregression.runs(run_id),
    PRIMARY KEY(provider,response_id)
);
INSERT INTO llmregression.capture_ids(provider,response_id,run_id)
SELECT r.provider,p.response_id,p.run_id
FROM llmregression.responses p JOIN llmregression.runs r USING(run_id);
CREATE UNIQUE INDEX runs_unique_manifest ON llmregression.runs(manifest_sha256);
CREATE TRIGGER immutable_capture_ids BEFORE UPDATE OR DELETE ON llmregression.capture_ids
FOR EACH ROW EXECUTE FUNCTION llmregression.reject_evidence_change();
