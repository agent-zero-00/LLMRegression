# Google Cloud deployment and operator notes

**[Live public dashboard](https://llmregression.34-29-156-220.sslip.io/compare)**

The hosted demo runs the same Python/CLI/Ollama/evaluator/PostgreSQL workflow as the Windows project. It runs entirely on a Google Cloud VM, independently of the developer's laptop. This directory contains reviewed Linux bootstrap, diagnostic and guarded cutover helpers; it is not a one-command deployment template for an arbitrary account or host. Inspect their declared paths, runtime pins, source preimages and host-specific prerequisites before use.

## Architecture and current resource bounds

```text
Anonymous visitor / authenticated operator
                 |
           HTTPS Caddy gateway :443
                 |
      Dashboard 127.0.0.1:8766
          |                    |
   native Ollama         PostgreSQL
 127.0.0.1:11434        127.0.0.1:5432
```

| Component | Hosted configuration |
|---|---|
| Compute | Ubuntu 24.04 amd64, e2-standard-4, 4 vCPU / 16 GiB, CPU-only inference |
| Storage | 50 GB persistent balanced boot disk; model/evidence state outside source |
| Runtime | Ollama 0.40.5, exact archive/executable/model digest checks |
| Generation | Pinned Llama 3.2 3B and Qwen 2.5 3B; one native execution lease |
| Advisory judge | Dedicated derived Phi-4-mini; release gating disabled |
| Database | PostgreSQL 18, schema migrations, NOLOGIN owner and restricted runtime role |
| Process ownership | Separate non-root systemd accounts for dashboard, Ollama and Caddy |
| Public ingress | TCP 80/443 only; SSH through IAP, no public application/model/database ports |

The public hostname uses the reserved external address and a publicly validated TLS certificate. Its shared demo capacity is finite. The VM, disk and public IP have hosting costs independently of inference request limits; the deployment uses the owner's trial allocation and does not establish a guaranteed credit lifetime or spending cap.

## Public and operator access

`LLMREGRESSION_PUBLIC_DEMO=1` explicitly enables hosted visitor restrictions. It is off by default in the local Windows workflow. `config/public_demo.json` declares the shared public policy:

- 24 generator request reservations per UTC day across all visitors.
- One source-labelled question per model comparison: two calls per slot, four for Run both.
- Fixed approved model identity per slot, 2048 output tokens per response, 8192 context tokens and the existing 600-second response deadline.
- One native request executes at a time; both slots may be accepted and queue independently.
- No automatic retry, hidden allowance extension, model migration, judge generation or runtime administration for anonymous visitors.

`public_demo.py` validates the public request before native metadata/dispatch and commits an OS-locked, atomically written shared admission journal under the host's writable work directory. Accepted/ambiguous reservations remain consumed, and corrupt or unexpectedly changed journal policies fail closed. It preserves the existing per-run request ledger and PostgreSQL evidence. The shared limit is single-host protection, not a distributed quota or dollar budget.

Visitors can read pages, verified run/judge/QA evidence, filters and exports. The separate operator login protects advanced runs, judge execution, QA launch, runtime control and cancellation/resume. `/operator` starts that login. Never publish or share the operator password with resume visitors.

Caddy overwrites `X-LLMRegression-Access` in every upstream branch, strips Authorization and sets the upstream Host to the loopback application address. Missing/unknown roles remain public in the backend. This trust boundary requires a private loopback upstream; a public client-supplied role header must never grant privilege. Exact Origin/Host/framing checks and request-body/connection deadlines remain enabled. `LLMREGRESSION_PUBLIC_ORIGIN` accepts one canonical HTTPS DNS origin; it does not authenticate a user or replace gateway validation.

## Bootstrap helpers and order

For a new, separately reviewed host:

1. Provision the VM, OS Login/IAP access, private service network boundaries and bounded resources in the intended project. Keep internal service ports closed.
2. Install OS prerequisites and use `install_ollama.sh` with the verified official archive recorded in `runtime_manifest.json`. Model cache lives under `/var/lib/llmreg-ollama/models`; runtime identity is separate from the application account.
3. Use `cache_models.py` to inspect metadata. `--download` is an explicit initial download/build step; matching cached models are reused. The byte-pinned judge recipe must not be normalized or silently changed. These operations do not generate answers.
4. Prepare the root-owned application and Python virtualenv using `prepare_application.sh`. Keep writable work/results/data-cache state separate from source.
5. Install PostgreSQL and use `bootstrap_database.py --initialize` only for a fresh installation. It creates a NOLOGIN owner, applies checksummed migrations and verifies the actual restricted runtime login. It refuses existing managed state rather than resetting evidence.
6. Install the reviewed dashboard service, then prepare Caddy and the separate operator password privately. The guarded `install_dashboard.py`, `prepare_https.py` and `enable_public_demo.py` consume exact reviewed bundle manifests/preimages; they are staged cutovers, not safe commands to repeat blindly on an existing installation.
7. Verify actual TLS, anonymous/operator boundaries, unchanged original SQL/captures, safe source QA and a separately authorized bounded genuine comparison. Public activation and model-quality success are separate acceptance results.

The first private preparation used whole-site authentication before anonymous limits were implemented and verified. That historical preparation policy is superseded by the current public/ operator split. Re-running its first-use helpers is not an upgrade procedure. `verify_private_workflow.py` and `resume_private_run.py` preserve the original first-cloud acceptance attempts; do not use their recorded run IDs as a new experiment or retry to seek a better score.

Keep runtime credentials in `/etc/llmregression/runtime.env` with `0640 root:llmregression`, outside Git and the application checkout. Windows `.env`, DPAPI migration credentials, raw responses and local model paths must not be copied into a cloud source archive. The NOLOGIN Linux owner uses postgres OS peer administration and explicit role assumption; runtime credentials do not own schema or immutable evidence.

## Existing host operations

Inspect service health and private operational logs through the authenticated IAP/SSH operator session:

```bash
sudo systemctl is-active llmreg-dashboard.service llmreg-ollama.service postgresql@18-main.service caddy.service
sudo journalctl -u llmreg-dashboard.service --since "10 minutes ago" --no-pager
sudo ss -ltnp
```

Use the actual project/zone/VM identifiers belonging to your deployment when opening that session. The Caddy admin API is disabled; use a reviewed, validated service restart instead of assuming `caddy reload` is available. Wait for accepted jobs to finish before maintenance, preserve root-only source/config backups, and never clear evidence or global request reservations as an error-recovery shortcut.

`bootstrap_database.py --verify-runtime` checks restricted runtime health/grants without migration or model generation. `run_isolated_qa.py` creates an exact disposable test database/role, verifies primary evidence is unchanged and removes only its owned disposable resources; it is not permission to test mutations against primary storage.

Safe App checks run through the existing operator QA workflow. A CLI report stored privately at an arbitrary output path does not automatically populate its browser pointer. A valid browser report must be checksum-verified, source-current and published through that workflow. Its subprocess isolates deployment access flags and DB/runtime mutation opt-ins; explicit public HTTP tests exercise visitor restrictions independently. Skips, missing reports, stale reports and errors stay visible.

## Observed acceptance and limitations

The initial Linux migration, protected runtime permissions, restart recovery and original-capture provenance repairs were checked on the actual host. The public cutover verified 16 anonymous pages, three role-forgery cases, seven privileged mutation guards, the existing operator login and unchanged primary SQL/model files/private credentials, without inference. Its source suite ran 166 tests with 46 skips and no failures/errors.

On 6 November 2026, 44 external HTTPS/security/read checks passed. One real anonymous browser Run both action made exactly four native calls with no reuse/retry/judge generation. Both changed answers matched the GSM8K label, both quality gates passed, the shared daily allowance decreased from 24 to 20, and both original saved-run views remained unchanged. This one-question smoke verifies the dispatch/evidence path; it cannot rank models. Historical quality failures and invalid advisory judge outputs remain genuine evidence.

The final operator-QA child-environment/report-pointer correction passed on the target on 6 November: 167 tests, 44 skipped records, zero failures/errors and zero model requests. The ordinary report matches the installed source and is visible on all five App checks pages. The 320 px Issues grid correction was verified on the hosted page without horizontal overflow. The repair preserved primary SQL, model evidence, credentials and the shared allowance byte-for-byte. Native browser Save As dialogs, out-of-domain generalization, high-concurrency load and an uptime/latency SLA are not established by these bounded checks. Do not describe a portfolio demo as a general production guarantee.
