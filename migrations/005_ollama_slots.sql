-- Add local slots without modifying or deleting historical evidence.
ALTER TABLE llmregression.runs DROP CONSTRAINT runs_provider_check;
ALTER TABLE llmregression.runs ADD CONSTRAINT runs_provider_check
CHECK(provider IN ('gemini','openrouter','openai','ollama_a','ollama_b'));
