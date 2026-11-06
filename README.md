# LLMRegression

**Catch regressions when an LLM prompt or model changes, and keep the evidence explaining the decision.**

LLMRegression is an evaluation framework with a public browser demo and a reproducible local workflow. It asks real models the same labelled questions, compares an original version (**baseline**) with a changed version (**candidate**), checks declared acceptance rules and saves the original results in PostgreSQL.

It is built for developers who need more than “the new prompt seems better.” You can see the expected answer, both actual model responses, what passed or failed, execution logs and previous comparisons in one traceable workflow.

**[Open the live LLMRegression demo](https://llmregression.34-29-156-220.sslip.io/compare)** — hosted on Google Cloud Compute Engine.

Visitors can browse genuine saved comparisons and launch a one-question test with Llama, Qwen or both, without signing in or providing API keys. The hosted CPU runs native Ollama inference; the developer's laptop does not need to stay on. A shared daily allowance protects the demo: **24 generator requests per UTC day**, **2 per model comparison** or **4 for both**, with one native request executing at a time. The dashboard displays remaining capacity. If the allowance is exhausted, saved results remain available.

Advanced runs, judge execution, software-QA launch and runtime/cancel/resume actions require the separate operator login. The same project also runs locally on Windows with Python, Ollama and PostgreSQL; the setup below covers that workflow. See [cloud architecture and operator notes](deploy/gcp/README.md) for the hosted boundaries.

![Compare page showing genuine saved model answers](docs/assets/compare.png)

## Contents

- [The problem](#the-problem)
- [What the project does](#what-the-project-does)
- [How it works](#how-it-works)
- [Models, dataset and stack](#models-dataset-and-stack)
- [Install and run](#install-and-run)
- [Use the dashboard](#use-the-dashboard)
- [Understand a result](#understand-a-result)
- [Test the project](#test-the-project)
- [GitHub Actions](#github-actions)
- [Repository structure](#repository-structure)
- [Security and data handling](#security-and-data-handling)
- [Known limitations](#known-limitations)
- [Troubleshooting](#troubleshooting)
- [Contributing and licensing](#contributing-and-licensing)

## The problem

A small prompt edit or model upgrade can improve some answers while breaking answers that previously worked. Text snapshots are insufficient: model wording can vary, and a successful API request does not mean the answer is acceptable.

LLMRegression makes that change reviewable:

1. Select source-labelled test questions.
2. Capture real answers from the original and changed versions.
3. Evaluate both with the same frozen rules.
4. Identify newly failing cases and changes in acceptance rate.
5. Produce a gate verdict that a developer or CI job can inspect.

The active task is GSM8K arithmetic, so source labels and numeric/final-answer rules determine the main gate. This is a working evaluation framework, not a general-purpose chatbot or a claim that a small sample can rank every LLM.

## What the project does

| Capability | What you get |
|---|---|
| Prompt/model regression testing | Baseline and candidate answers on the same selected questions |
| Two-model comparison | Separate Llama and Qwen results with matching source/settings checks |
| Expected versus actual answers | Source label, full model output, parsed final answer and acceptance reasons |
| Rule-based release gate | New-failure, pass-rate-drop and minimum-acceptance thresholds |
| Dedicated advisory LLM judge | Phi reviews saved baseline/candidate answers in both answer orders |
| Traceable evidence | Original captures, checksums, dataset/prompt/model/options identities, usage and latency |
| Durable execution | Queued native inference, request reservations, finite budgets and operator-controlled cancellation/resume |
| Previous comparisons | History filters, source-compatible comparisons, charts and a run ledger |
| Export and investigation | CSV, print/Save PDF, browser-local notes and shareable dashboard view links |
| Separate software QA | Functional, database, recovery and security concern pages with measured results |
| CI integration | Pinned source checks, an actual ephemeral PostgreSQL job and a guarded manual native-inference job |

**No mocked API, authored model answer or forced passing score is used.** Configuration values such as model IDs, seeds and thresholds are declared settings; predictions and verdicts come from actual inference and evaluation.

## How it works

```mermaid
flowchart TD
    A[Choose questions and settings] --> B[Verify pinned GSM8K data and labels]
    B --> C[Reserve the allowed requests]
    C --> D[Capture real baseline and candidate answers]
    D --> E[Validate provenance and apply frozen rules]
    E --> F[Calculate paired regression gate]
    F --> G[(Save immutable PostgreSQL evidence)]
    G --> H[Inspect answers, reasons, logs and history]
    G --> I[Optional dedicated Phi review]
    I --> J[Save advisory review or explicit error]
```

For a prompt comparison, each generator answers both the original and changed prompt. For an approved model migration, instructions are frozen while baseline/candidate model identity changes. Comparing Llama with Qwen is a separate view across those model-specific runs.

Both model slots can submit independently. **One native worker executes at a time** and the peer queues, on both the single-GPU laptop and the CPU-only hosted VM. Asynchronous submission does not mean simultaneous model execution. Each slot retains its own progress, logs, results and errors.

Before dispatch, the runner reserves its request allowance. Completed responses are journalled with their identities. Cancellation and resume preserve frozen settings and saved response IDs; saved answers are not replayed as new inference. See [architecture](docs/ARCHITECTURE.md) for component boundaries.

## Models, dataset and stack

| Item | Current configuration |
|---|---|
| Backend | Python 3.12, CLI and local HTTP dashboard |
| Frontend | Separate HTML/CSS/JavaScript pages; no frontend framework required |
| Inference | Native loopback Ollama 0.40.5 |
| Generator A | `llama3.2:3b` |
| Generator B | `qwen2.5:3b` |
| Dedicated judge | `llmreg-phi4-mini:3.8b`, derived from Phi-4-mini |
| Storage | PostgreSQL 18, versioned SQL migrations, restricted runtime role |
| Active dataset | Original GSM8K test split: 1,319 source-labelled rows |
| Main evaluator | Numeric/final-answer rules; paired regression thresholds |
| Structured validation | Declared JSON Schema contracts |
| Automation | GitHub Actions source/database checks; opt-in trusted Windows inference |

Dataset revision/SHA-256 and model role/digest pins are committed. Downloaded datasets and weights are not. The tested workstation has 16 GB RAM and an RTX 3060 Laptop GPU with 6 GB dedicated memory; this is an observed setup, not a universal minimum. See [data and models](docs/DATA_AND_MODELS.md).

## Install and run

### Prerequisites

- Windows with PowerShell and Python 3.12.
- PostgreSQL 18 and its command-line tools.
- The reviewed Ollama 0.40.5 runtime and approved cached models.
- Internet for initial package, dataset and model downloads.
- Optional Node.js for the independent JavaScript statistics verifier.

### 1. Clone and install Python dependencies

```powershell
git clone https://github.com/agent-zero-00/LLMRegression.git
Set-Location LLMRegression
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements-tooling.txt
.\.venv\Scripts\python.exe -m pip install -r requirements-database.txt
```

### 2. Complete one-time local setup

Follow [SETUP_WINDOWS.md](docs/SETUP_WINDOWS.md). It covers:

1. Creating the PostgreSQL database and initial owner role with hidden password prompts.
2. Applying migrations and switching the application to a restricted runtime login.
3. Saving private operator migration credentials separately under Windows DPAPI.
4. Configuring the pinned Ollama executable and model cache outside cloud-synced folders.
5. Downloading the two generators and building the dedicated Phi judge recipe.

Use `.env.example` only for a **new** private `.env`; never overwrite an existing setup. The example contains public connection fields and a blank password. Do not add cloud keys or migration credentials to the runtime file.

### 3. Start the dashboard

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\scripts\Start-Workflow.ps1' -Port 8771 -LogLevel INFO -LogFile 'results\logs\dashboard.log'
```

Open **http://127.0.0.1:8771/compare** and keep the terminal running. The script uses the project virtual environment and private `.env`, and reuses cached models. Normal startup sends no inference or model download.

On a fresh database, saved comparisons are empty until a genuine run completes. Screenshots in this README are recorded demonstrations; they do not populate a new installation.

## Use the dashboard

| Page | What to do |
|---|---|
| **Compare** | Run either model or both. Inspect expected/actual answers, baseline disclosures, acceptance reasons and per-model logs. Public runs use the displayed fixed limits; local/operator runs also expose advanced settings. |
| **History** | Review previous comparisons; filter dates/models/gates/cohorts; select trend points and table rows; compare source-compatible cases; export CSV or print. |
| **Issues** | Investigate completed quality failures separately from generation technical errors and their recorded origins. |
| **Evaluation** | Open dedicated regression, comparative, rule, provenance, LLM-judge and judge-alignment topics. |
| **App checks** | Inspect measured functional, database, recovery and security reports. Running software QA requires local/operator access. |

### First real comparison

1. On Compare, start with **1 question per model** and inspect the explicit completion/request settings.
2. Click **Run both models**, or use either independent model button.
3. Watch each job's own accepted/queued/running state and terminal log.
4. After completion, select the saved question. Compare the source's **Expected answer** with both full actual answers and the acceptance explanations.
5. Open History to review the saved records and export their original values.

Each model needs a baseline and candidate call per question: **2 × N requests per model, 4 × N for both**. One question for both models therefore uses four genuine local requests. Finite completion safeguards remain; there are no automatic retries or silent allowance extensions.

The shared Normal/Easy selector lists actual saved question sets. Both profiles use the same backend and evaluation path. Browsing a saved set or configuring its settings does not call a model. Selecting incompatible historical runs must show a mismatch rather than invent a matched comparison.

### Optional judge review

With local/operator access, open Evaluation → LLM-as-a-Judge and select matching saved A/B sources and the dedicated Phi judge. Public visitors can inspect existing judge evidence. It judges original saved answers; it does not regenerate them. Each source/case needs two requests to swap answer positions, or four requests for both sources.

Inspect both orientations and the original numeric gate. Missing/rejected reviews stay unavailable, with their saved raw evidence. **Phi is advisory and cannot approve a release**: independent human calibration is missing, and real tests exposed position-sensitive and contradictory judgments.

### Inspect terminal logs

```powershell
Get-Content -LiteralPath '.\results\logs\dashboard.log' -Tail 40 -Wait
```

Correlate request/run/provider/model/case/version with the file/function/line, saved capture, evaluation and database events. Browser-reported clicks are not proof of backend success. Routine logs omit credentials and raw answer bodies; original answers remain in the evidence store.

## Understand a result

**Baseline** is the original version. **Candidate** is the proposed change. A **gate** applies the declared release criteria to their paired results.

The default gate requires:

- Zero newly failing questions.
- No drop in overall acceptance rate.
- Candidate acceptance of at least 50%.

A model response is acceptable when its unambiguous numeric final answer matches the source label and follows that run's frozen format. New suites allow a numeric-only value or explanatory working ending in one terminal `Final answer: <number>` line. The evaluator does not guess a final value from arbitrary numbers in prose.

Example from a genuine recorded Qwen comparison, question `gsm8k_0752`:

| Source expected answer | Baseline final answer | Candidate final answer | Result |
|---|---|---|---|
| 240 | 300 | 1200 | Quality gate FAIL |

Both answers used acceptable final-answer formatting but gave wrong values. The pipeline completed successfully and correctly rejected the candidate's acceptance rate. These are observed answers, not a hand-authored fixture or a general model ranking.

| Outcome | Meaning |
|---|---|
| **Quality PASS** | The completed comparison satisfies its declared gate. |
| **Quality FAIL** | Completed model answers violate the declared quality criteria. This is not an API outage. |
| **Technical ERROR / cancellation** | Execution could not produce a complete valid evaluation. Inspect the category and saved evidence; no quality verdict is invented. |
| **Judge INCONCLUSIVE / rejected output** | The advisory judge could not provide a usable assessment under its protocol. The numeric gate remains unchanged. |

## Test the project

### Safe software QA

```powershell
$taskReport = 'results\software_qa\qa_' + [DateTime]::UtcNow.ToString('yyyyMMdd_HHmmss_fffffff') + '.json'
.\.venv\Scripts\python.exe -B -m llmregression.qa --out $taskReport
```

This profile makes no model calls and does not enable primary-database mutation tests. It can download the pinned public dataset once. Evidence-dependent tests skip explicitly when genuine captures are absent; an empty clone does not inherit another workstation's results. Negative metadata/operator inputs test guards without pretending to be generated model evidence.

### Explicit genuine end-to-end check

Only while generator/judge jobs are idle, and when you intend four new native requests:

```powershell
$taskLive = 'results\live_check_' + [DateTime]::UtcNow.ToString('yyyyMMdd_HHmmss_fffffff') + '.json'
.\.venv\Scripts\python.exe -B scripts/verify_ollama_workflow.py --execute-local --case-count 1 --selection-seed developer-workflow-2026 --out $taskLive
```

This exercises the real HTTP handler → CLI → Ollama → capture → evaluation → PostgreSQL path, including queueing, cancellation and same-ID resume. It observes the actual first checkpoint, retains the saved response ID/allowance and refuses proof overwrite. Workflow verification and `all_quality_gates_passed` are separate: a detected bad answer is not a software failure.

See [TESTING.md](docs/TESTING.md) for page-level checks, runtime/statistics commands, isolation rules and CI details.

### Recorded local verification

On 4 November 2026, the local acceptance recorded:

| Check | Observed result |
|---|---|
| Source and clean-environment QA | 108 passed, 34 skipped each; no software failures/errors |
| Real isolated database/runtime QA | 133 passed, 9 skipped; no software failures/errors |
| Genuine native requests | 8 generator + 3 judge requests; no cloud calls or automatic retries |
| Saved generator comparisons | 4 comparisons: 2 quality passes and 2 quality failures |
| Advisory judge behavior | 1 INCONCLUSIVE review and 1 contradictory output rejected without a verdict |
| Responsive browser checks | 16 routes at 4 widths, including 320 px: 64 checks passed |
| Evidence and exports | Exact source/answer reconciliation, CSV, two visually reviewed PDF pages and isolated backup restoration |

These are dated workstation measurements, not promises of identical scores. Each QA profile reports skipped checks honestly; hosted software CI and hosted native inference are separate forms of evidence.

### Recorded public cloud verification

On 6 November 2026, a fresh anonymous browser submission completed one shared GSM8K question through both generators, the existing CLI/capture/evaluator workflow and PostgreSQL:

| Check | Observed result |
|---|---|
| External TLS and public access | 44 real checks passed: pages/assets/evidence, forged-role rejection, protected operator actions and invalid-input/origin rejection |
| Fresh native inference | Exactly 4 new requests; no response reuse, automatic retries, judge calls or allowance extensions |
| Llama original / changed | 1/1 accepted / 1/1 accepted; quality gate PASS |
| Qwen original / changed | 0/1 accepted / 1/1 accepted; original final-answer punctuation failed the frozen format; quality gate PASS |
| Shared admission | Remaining daily allowance changed from 24 to 20 |
| Persistence | 2 new completed comparisons; 4 total hosted runs; both original saved-run views unchanged |

Both new candidate answers matched the public source label `220` for `gsm8k_0591`. These are actual observations, not a prefilled demo or a model ranking. The two earlier genuine quality failures and rejected advisory judge attempts remain visible. The final 6 November operator QA ran 167 tests with 44 skipped records and no failures/errors, making zero model requests. Its ordinary checksum-verified report is visible on all App checks pages and matches the installed source snapshot. Database mutation checks are deliberately disabled in this safe profile; the separate 5 November isolated PostgreSQL QA passed without changing primary evidence. Skipped checks are not passes.

![History with genuine passing and failing comparisons](docs/assets/history.png)

## GitHub Actions

The workflow runs software checks on pushes and pull requests:

1. **source-checks** verifies public source/contracts and uploads its measured QA report.
2. **database-checks** uses an actual ephemeral PostgreSQL 18 database with isolated test guards.
3. **local-live-gate** is manual-only on a trusted Windows Ollama runner, behind its configured environment. It is skipped on ordinary pushes and never executes pull-request code on the laptop.

Action references and Python dependencies are pinned. The database job's declared password belongs only to its disposable CI service; it is not a production credential. Local runtime credentials and model weights must never be uploaded. Inspect the actual Actions run before claiming hosted success. Setting up a self-hosted runner is optional and requires its own security review.

## Repository structure

```text
LLMRegression/
├── .github/workflows/       Source, database and guarded live CI
├── config/                 Prompts, thresholds, model roles, limits and judge protocol
├── data/                   Pinned dataset manifests; downloaded cache is ignored
├── docs/                   Setup, architecture, testing, data/model notes and screenshots
├── deploy/gcp/             Reviewed Linux/cloud bootstrap and operator helpers
├── llmregression/          Inference, validation, evaluation, storage, orchestration and UI
├── migrations/             Ordered PostgreSQL schema migrations
├── scripts/                Startup, private setup, verification and operator utilities
├── tests/                  Source, genuine-evidence and isolated-service checks
├── .env.example            Public connection template with blank private password
└── requirements-*.txt      Pinned dependency profiles
```

Generated `results/`, downloaded data/models, local agent instructions and planning notes are intentionally excluded from Git. A clone starts with no saved comparisons. Reviewed screenshots demonstrate previous real behavior and are never replayed as fresh inference.

## Security and data handling

- Inference uses the native local loopback endpoint; no cloud fallback is attempted.
- Private `.env`, model/runtime paths, weights, raw logs, dumps and DPAPI files are ignored.
- The application uses a restricted database role; operator migration credentials are stored separately.
- Source hashes, frozen settings and capture identities prevent silently mixing unrelated results.
- Requests/output budgets, local-origin validation and bounded execution protect the workflow.
- Browser notes remain local to that browser. Hosted view links open public saved results; local links require that local server to be running.

The hosted demo uses a Caddy HTTPS gateway, restricted PostgreSQL runtime login and separate non-root services. Only ports 80/443 are public; application, Ollama and PostgreSQL listen on loopback. Caddy overwrites the upstream access-role header on every route and strips credentials; the application independently restricts public actions and commits a locked, durable shared reservation before dispatch. The raw loopback application must never be exposed directly.

Public admission is enabled explicitly on the cloud host and is off by default locally. One question, fixed generator identities, 2048 output tokens per response, 8192 context tokens and a 600-second response deadline bound each public run. Accepted/ambiguous reservations are not refunded; invalid/corrupt admission state fails closed. This is a single-host request/compute limit, **not a Google Cloud dollar-spend cap** or a distributed quota. The VM, disk and public IP consume the hosting account's resources independently of model-request admission.

## Known limitations

- Small, repeatedly exposed public GSM8K samples verify mechanics; they cannot establish dependable rankings or out-of-domain accuracy.
- Numeric/final-answer acceptance does not certify every reasoning step in a worked solution.
- Phi is a dedicated family but is not a qualified human-aligned judge. Position sensitivity, disagreement and invalid output remain visible; Phi/NLI do not control the release gate.
- Supported paths include the tested Windows local workflow and Ubuntu CPU deployment. Inference latency depends on the host; GPU acceleration is not used by the hosted demo.
- The native Windows Save-dialog interaction and hosted capacity/SLA are not established by local print/concurrency checks.
- Hosting is currently Google Cloud, not Render. The public demo has shared finite capacity and no high-availability or latency SLA.

## Troubleshooting

| Symptom | What to check |
|---|---|
| Page unavailable | Local: keep the startup terminal open and use its actual port. Hosted: check the VM, Caddy/TLS and service health; do not expose internal ports. |
| No saved testcases | A fresh DB is empty. Run a real comparison; no demo answer is automatically inserted. |
| Run controls unavailable | Inspect PostgreSQL/runtime status and installed model tags/digests. Use the setup guide; no model download occurs on normal startup. |
| Model appears queued | One native execution lease runs work at a time. Inspect that model's own job/log. |
| Quality gate failed | Compare expected and actual answers plus format/threshold reasons. A successful request can contain a wrong answer. |
| Judge output rejected | Inspect the preserved raw assessment and protocol violation. Do not repair or retry it to force a score. |
| Database permission error | Use the restricted runtime login for the app and the separate operator tool for migrations; never disable integrity checks to bypass it. |
| QA skips on a new clone | Read the skip reasons. Genuine capture, runtime or explicit isolated-service prerequisites may not exist yet. |

## Contributing and licensing

For a bug report, include the page/command, selected run/case/review IDs, expected versus observed behavior and redacted log lines. Do not publish credentials, private configuration or sensitive answers. Run the relevant software checks before proposing changes; never replace a real model result with a fabricated passing response.

Data and model licenses apply separately; refer to [upstream sources](docs/DATA_AND_MODELS.md) and the committed manifests/role definitions. The project source is licensed under the [MIT License](LICENSE). Dataset/model terms apply separately, and no model weights are redistributed here.
