# Testing and CI

## Safe software checks

```powershell
$taskReport = 'results\software_qa\qa_' + [DateTime]::UtcNow.ToString('yyyyMMdd_HHmmss_fffffff') + '.json'
.\.venv\Scripts\python.exe -B -m llmregression.qa --out $taskReport
```

This profile makes no model calls and does not enable primary-database mutation suites. It may download the checksum-pinned public GSM8K source once. Results include explicit skip reasons: no genuine capture means no invented answer or replayed fixture. Clean clones therefore have different pass/skip counts from a workstation with saved experiments.

With the local application running:

```powershell
.\.venv\Scripts\python.exe -B scripts/verify_runtime_controls.py --port 8771
.\.venv\Scripts\python.exe -B scripts/verify_dashboard_statistics.py
node scripts/verify_dashboard_statistics.cjs
.\.venv\Scripts\python.exe -B -m llmregression db verify --log-level WARNING
```

Runtime guards inspect real readiness and reject invalid requests without inference. The Python and JavaScript statistics implementations provide independent verification.

## Explicit real-inference verification

Only while generator/judge jobs are idle, and only when you intend four genuine local requests:

```powershell
$taskLive = 'results\live_check_' + [DateTime]::UtcNow.ToString('yyyyMMdd_HHmmss_fffffff') + '.json'
.\.venv\Scripts\python.exe -B scripts/verify_ollama_workflow.py --execute-local --case-count 1 --selection-seed developer-workflow-2026 --out $taskLive
```

The real local HTTP handler submits the existing CLI/native inference/gate/SQL path. The verifier observes the actual first checkpoint, queued peer, cancellation and same-ID resume, preserving request allowance and the original saved response ID. It refuses proof overwrite, makes no automatic retries and does not silently increase output budgets. Workflow success is separate from `all_quality_gates_passed`: a correctly detected bad model answer can fail its gate while platform verification succeeds.

## Browser verification

| Page | Check |
|---|---|
| Compare | Run both or either model intentionally; inspect distinct IDs/progress/logs. Compare expected label with each full candidate/baseline response and its acceptance reasons. Selecting saved questions makes no call. |
| History | Filter dates/models/gates/cohorts; use all sorts, trend drilldowns and row actions. Different question sets must not produce a false question-level comparison. Export original case rows; inspect print layout. Notes are browser-local. |
| Issues | Distinguish completed quality failures from generation technical errors. Missing origins remain unclassified. |
| Evaluation | Open each separate regression/comparison/rules/provenance/alignment concern. Inspect declared policy and actual evidence. |
| Judge | Choose matching saved A/B sources and dedicated Phi. Estimates are 2 requests per source/case for the swapped orders. An invalid review must show saved raw evidence and no verdict; missing peer scores cannot be substituted. Judgments stay advisory. |
| App checks | Run the safe profile; inspect each functional/database/recovery/security concern's status, search, pagination and explicit skips. |

Correlate UI identities with file/function/line and request/run/model/case/version in the terminal. Browser interaction telemetry is not backend-success proof. Credentials and raw answer text are intentionally absent from routine operational logs.

## Database integration and hosted Actions

The committed workflow defines Ubuntu source checks and a real ephemeral PostgreSQL 18 job using an exact `llmregression_qa_ci` database. The isolated profile requires explicit flags and refuses non-loopback targets, missing `_qa_` names and URI overrides. Never enable mutation suites against your primary database.

The trusted Windows `local-live-gate` is manual-only, requires protected runner/environment setup and is skipped on ordinary pushes and pull requests. Do not install a self-hosted runner for untrusted pull-request code. Its optional credentials belong in the chosen protected runner/environment, never source. Inspect actual GitHub Actions receipts; local success is not a hosted run.

The dated local acceptance is summarized in README. Current screenshots are real saved observations, not QA fixtures. Native Windows Save-dialog interaction, hosted capacity/SLA, independent human judge alignment and public Render access are not established by these local checks.


## Hosted public-demo checks

Use a fresh browser session without cached operator credentials. Compare should show Public demo, the shared remaining allowance and fixed one-question settings. The same native workflow runs on the host; browsing a saved run never generates another response. One explicit Run both submission reserves four requests. Inspect both queued/running/finished states, matching source labels, full actual responses, independent logs, captured IDs and the newly persisted History rows. Gate FAIL is a legitimate result; never rerun merely to obtain a PASS.

Verify anonymous `/api/state` reports `access.operator=false`, forged access headers remain public, and privileged POSTs require the operator login. Invalid larger-case/model-migration/budget overrides must be rejected before dispatch. The filesystem/concurrency/process admission tests use real isolated journals and the HTTP tests use actual handlers, not mocked model clients. Current live checks must not silently consume more requests than explicitly authorized.

Operator App checks must launch the existing safe QA subprocess and save a checksum-verified report plus its ordinary `results/software_qa/latest.json` pointer. A private CLI receipt in another output directory is not automatically displayed. The QA subprocess explicitly isolates the live public-access flag; this does not change the parent application's permissions. Missing, failed and stale reports remain labelled as such.

Do not exercise mutation suites against primary storage. Keep the existing disposable-database validation and source-specific skip reasons. Native browser Save As dialogs require verification of the resulting actual file; a timeout waiting for a browser download event alone is not evidence that a download completed or that application export logic failed.
