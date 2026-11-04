# Current configuration

23October2026: `operations.json` declares local HTTP admission/socket and PostgreSQL lock/statement limits; `generation.json` declares generator context and temperature. `llmregression.settings` validates exact fields/types/bounds and process/private-file overrides. See docs/PREDEPLOYMENT_AUDIT_2026-10-23.md for names/precedence. Historical frozen native options validate independently of today's selected configuration. Do not change settings mid-run.

The runtime `.env` must not contain operator migration credentials. The Windows setup helper now writes an operator-bound DPAPI file outside the project/OneDrive; use scripts/run_database_migrations.py under that operator. Separate OS identities remain necessary for the secured worker. Actual primary cutover has not been executed by the agent.

- `gate.json`: explicit numeric/format regression policy. Thresholds are policy, not fabricated model scores; do not lower them to force a pass.
- `gsm8k_baseline.txt` / `gsm8k_candidate.txt`: real instruction templates sent with original public source questions. Model migration uses the same baseline template for both models to isolate a model change.
- `campaign_20261016_ollama.json`: **current proposed campaign**. Frozen after the Ollama smoke checks, excluding all16 examined source indices. Development200, calibration200 and holdout385 questions are disjoint and exclude those16. This is preparation, not a completed or adequately powered paired/domain evaluation.
- `campaign_20261014.json` / `campaign_20261014_final.json`: immutable historical protocols. The later Ollama smoke tests touched source index218 in the latter's holdout, so it must not be described as an untouched current holdout. Do not overwrite these files or use them for a new untouched-holdout claim.
- `runtime_grants.sql`: separate runtime database privileges. Permanent private role cutover is tracked in STATUS.md; the existence of this file does not establish that cutover.

Downloaded native model IDs/digests/options are frozen into each actual run. UI defaults are editable model configurations, not canned responses. Original source manifests and saved labels remain the evaluation truth. After further exploratory inspection, review exclusions and create a new protocol rather than changing a frozen one. Public benchmark training contamination remains unknown.

- `model_roles.json`: current approved generator/judge roles, documented model-card lineage and digest pins. Llama/Qwen generate; Phi-4-mini evaluates. Reject unknown tags/aliases or changed pins rather than silently trusting their names. Family identity is documented lineage, not a statistical independence claim. Cached weights are reused. Review an explicit policy update if an upstream mutable tag changes.

- `PhiJudge.Modelfile` and `judge_build.json`: reproducible local judge definition with the same original Phi weights, corrected legacy system terminator, base/recipe/derived/effective-template pins. Current runtime uses native GGUF Jinja and llama.cpp for the derived tag. Original Phi remains cached; only the derived judge tag is role eligible. Model creation is not inference or calibration.
# Complete-solution generation profile —23October2026

`generation.json` defines matched8192context/0.2temperature defaults. `completion.json` strictly versions default2048/max4096output tokens and600seconds per response. New runs freeze both profiles; resumes retain their saved settings, including legacy512maximum/180seconds. Current prompts allow short worked solutions with one explicit terminal final-answer line. Questions/labels still come from pinned GSM8K; no response is embedded in configuration. Finite local budgets protect the computer and do not guarantee mathematical correctness.
