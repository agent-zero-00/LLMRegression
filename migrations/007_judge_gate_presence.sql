-- SQL CHECK treats NULL as satisfied. Require the explicit JSON false value too.
ALTER TABLE llmregression.judge_reviews ADD CONSTRAINT judge_release_gate_present
CHECK (record ? 'release_gate_enabled' AND record->'release_gate_enabled' = 'false'::jsonb);
