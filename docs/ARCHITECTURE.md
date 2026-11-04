# Architecture

## Execution and evidence

```mermaid
flowchart LR
  UI[Separate dashboard pages] --> API[Local HTTP orchestration]
  API --> CLI[Fixed CLI subprocess]
  CLI --> DATA[Pinned GSM8K selection]
  DATA --> CONTROL[Request reservations and journals]
  CONTROL --> OLLAMA[Real native Ollama inference]
  OLLAMA --> CAPTURE[Original responses and provenance]
  CAPTURE --> GATE[Declared paired rule gate]
  GATE --> PG[(PostgreSQL evidence)]
  PG --> UI
  PG --> JUDGE[Dedicated advisory Phi review]
  JUDGE --> PG
```

Both generator slots submit independently. One process-wide GPU lease serializes native work on the tested single-GPU laptop. An accepted/queued job is not a completed evaluation. Each model answers baseline and candidate versions of the same selected questions; model migration freezes equal instructions while changing approved model identity.

## Boundaries

| Component | Responsibility |
|---|---|
| dashboard / CLI | Validate actions, submit fixed commands and project actual state |
| gsm8k / data / provenance | Verify pinned source bytes, schemas, labels and response lineage |
| ollama_local / local_runtime | Loopback-only native inference and owned runtime lifecycle |
| run_control / capture_journal / recovery | Reserve before dispatch; track consumed/ambiguous requests; retain durable checkpoints |
| engine / final_answers / schema_rules | Apply declared assertions and paired regression thresholds |
| postgres / judge_store | Transactional immutable source/capture/evaluation evidence |
| judge / judge_jobs / model_roles | Dedicated-model eligibility, swapped-order assessments and advisory/error separation |
| dashboard assets | Present verified projections, expected/actual answers, logs and history |

Compare, History, Issues, Evaluation and App checks remain separate pages. Evaluation and software QA have dedicated concern documents; shared validation and persistence are not duplicated per page.

## Gate versus execution outcome

The default numeric gate requires zero new failures, no aggregate pass-rate drop and candidate acceptance of at least 0.5. A wrong or malformed model answer is a quality failure. Transport, storage, budget and invalid-judge-output errors do not manufacture a quality verdict. Cancellation preserves saved response IDs and frozen settings; resume consumes only the remaining explicit allowance.

The runtime database login has restricted privileges. A separate Windows DPAPI-protected operator configuration handles migration credentials. `.env`, runtime paths, weights and generated evidence are never committed. Correlated operational logs identify request/run/provider/model/case/version without exposing credentials or raw answer bodies.

## Scientific scope

Numeric/final-answer rules remain authoritative. The dedicated Phi judge is advisory and unqualified: observed position sensitivity and contradictory output are retained. Human alignment and semantic qualification require independent evidence before becoming gates. Published screenshots are original observations, not an inference cache or a model ranking.
