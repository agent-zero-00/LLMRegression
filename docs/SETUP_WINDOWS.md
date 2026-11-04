# Windows setup

Use PowerShell from the cloned repository. The validated stack is Python 3.12, PostgreSQL 18 and native Ollama 0.40.5. The tested laptop has 16 GB RAM and an RTX 3060 Laptop GPU with 6 GB dedicated memory; this is an observed configuration, not a universal minimum.

## 1. Python dependencies

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements-tooling.txt
.\.venv\Scripts\python.exe -m pip install -r requirements-database.txt
```

The numeric workflow needs no cloud API key. `requirements-semantic.txt` is optional historical ONNX research. Node is only required for the independent JavaScript statistics verifier.

## 2. PostgreSQL bootstrap

Install PostgreSQL 18 from the official Windows distribution with server/command-line tools; StackBuilder add-ons are unnecessary. Keep its data directory outside cloud-synced folders. Choose a private administrator password and available port. The commands below use 5433; use your actual port consistently.

```powershell
& 'C:\Program Files\PostgreSQL\18\bin\psql.exe' -h 127.0.0.1 -p 5433 -U postgres -d postgres -W
```

In psql, for a new installation only:

```sql
CREATE ROLE llmregression_app LOGIN;
\password llmregression_app
CREATE DATABASE llmregression OWNER llmregression_app;
\q
```

Passwords are entered at hidden prompts. Never overwrite existing roles or data just to follow bootstrap instructions.

```powershell
if (Test-Path -LiteralPath '.env') { throw 'Existing private settings found; do not overwrite.' }
Copy-Item -LiteralPath '.env.example' -Destination '.env'
.\.venv\Scripts\python.exe -B scripts/configure_database.py
.\.venv\Scripts\python.exe -B -m llmregression db init
powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\scripts\Configure-PostgresRoles.ps1' -Port 5433
.\.venv\Scripts\python.exe -B scripts/configure_runtime_database.py --migrator-config "$env:LOCALAPPDATA\LLMRegression\migrator.dpapi.json"
.\.venv\Scripts\python.exe -B -m llmregression db status
.\.venv\Scripts\python.exe -B -m llmregression db verify --log-level WARNING
```

Edit only the public connection fields in the new `.env` if the port/user differs. The first utility privately verifies the owner password. The role script uses an administrator prompt to create restricted runtime grants and set its password. The runtime utility stores owner credentials separately under Windows DPAPI and switches `.env` to the restricted login. Never run `db init` as that runtime role. Future migrations use `scripts/run_database_migrations.py` with the separate protected configuration.

## 3. Pinned local runtime and cached models

Obtain Ollama 0.40.5 from its official release and verify the published archive checksum before using it. Put its executable on PATH. Do not replace or stop an unrelated running daemon.

```powershell
if (Test-Path -LiteralPath '.ollama-runtime.json') { throw 'Existing runtime settings found; do not overwrite.' }
$taskOllamaExe = (Get-Command ollama.exe -ErrorAction Stop).Source
$taskVersionText = ((& $taskOllamaExe --version) | Out-String).Trim()
if ($taskVersionText -notmatch '0\.40\.5') { throw 'Install/review the pinned Ollama runtime first.' }
$taskRuntime = @{
    version = '0.40.5'
    executable = $taskOllamaExe
    executable_sha256 = (Get-FileHash -LiteralPath $taskOllamaExe -Algorithm SHA256).Hash.ToLowerInvariant()
    models_directory = (Join-Path $env:LOCALAPPDATA 'LLMRegression\OllamaModels')
}
New-Item -ItemType Directory -Path $taskRuntime.models_directory -Force | Out-Null
[System.IO.File]::WriteAllText((Join-Path (Get-Location).Path '.ollama-runtime.json'), ($taskRuntime | ConvertTo-Json), [System.Text.UTF8Encoding]::new($false))
powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\scripts\Start-Ollama.ps1' -PullModels
```

Initial installation downloads the approved generator and Phi weights and builds the derived judge recipe. Installed tags are reused; `-UpdateModels` is an explicit version-changing action, not a routine startup option. Model digests and the judge recipe must match the reviewed configuration. Hashing a file locally detects change; it does not replace verifying publisher/release provenance. Model licenses apply separately.

## 4. Start

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\scripts\Start-Workflow.ps1' -Port 8771 -LogLevel INFO -LogFile 'results\logs\dashboard.log'
```

Open http://127.0.0.1:8771/compare. The first database is empty until a real comparison finishes. Normal startup sends no inference/download. Keep the terminal open. One native worker runs at a time; accepted peer work can queue. Follow [testing](TESTING.md) before interpreting a gate or judge result.
