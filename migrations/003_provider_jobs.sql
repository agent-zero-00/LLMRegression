ALTER TABLE llmregression.attempts ADD COLUMN claim_token text;
ALTER TABLE llmregression.attempts ADD COLUMN heartbeat_at timestamptz NOT NULL DEFAULT now();
-- Rows left running by older processes have no renewable claim.
UPDATE llmregression.attempts SET status='error',finished_at=now(),
    error='Legacy process interrupted; captured files retained.' WHERE status='running';
CREATE UNIQUE INDEX one_running_attempt_per_provider
    ON llmregression.attempts ((request->>'provider')) WHERE status='running';
