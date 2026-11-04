param([switch]$PullModels,[switch]$UpdateModels,[switch]$Foreground)
$ErrorActionPreference='Stop'
if($Foreground -and ($PullModels -or $UpdateModels)) { throw 'Use -PullModels/-UpdateModels separately before -Foreground; foreground mode only serves the existing local cache.' }
$taskRoot=Split-Path $PSScriptRoot -Parent
$taskPython=Join-Path $taskRoot '.venv\Scripts\python.exe'
if(-not (Test-Path -LiteralPath $taskPython)) { throw 'Project virtual environment is missing; install requirements-database.txt first.' }
Push-Location -LiteralPath $taskRoot
try {
    $taskResolvedText=& $taskPython -c "import json; from llmregression.ollama_local import endpoint; from llmregression.settings import generation_options; print(json.dumps(dict(base_url=endpoint(),num_ctx=generation_options()['num_ctx'])))"
    if($LASTEXITCODE -ne 0) { throw 'Local runtime settings failed validation; no process started.' }
    $taskResolved=$taskResolvedText | ConvertFrom-Json
} finally { Pop-Location }
$taskBaseUrl=$taskResolved.base_url
$taskConfigPath=Join-Path $taskRoot '.ollama-runtime.json'
if(-not (Test-Path -LiteralPath $taskConfigPath)) { throw 'Missing .ollama-runtime.json. Install Ollama for Windows or configure the verified portable runtime paths.' }
$taskConfig=Get-Content -LiteralPath $taskConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
if(-not (Test-Path -LiteralPath $taskConfig.executable)) { throw 'Configured Ollama executable is missing.' }
$taskHash=(Get-FileHash -LiteralPath $taskConfig.executable -Algorithm SHA256).Hash.ToLowerInvariant()
if($taskHash -ne $taskConfig.executable_sha256) { throw 'Ollama executable differs from the configured SHA256 pin. Review the installation before running.' }
$env:OLLAMA_MODELS=$taskConfig.models_directory
$env:OLLAMA_HOST=$taskBaseUrl.Substring('http://'.Length)
$env:OLLAMA_NO_CLOUD='1'
$env:OLLAMA_MAX_LOADED_MODELS='1'
$env:OLLAMA_NUM_PARALLEL='1'
$env:OLLAMA_CONTEXT_LENGTH=[string]$taskResolved.num_ctx
$taskLogDir=Join-Path $taskRoot 'work\ollama_logs'
New-Item -ItemType Directory -Path $taskLogDir -Force | Out-Null
$taskRunning=$false
try { Invoke-RestMethod "$taskBaseUrl/api/version" -TimeoutSec 2 | Out-Null; $taskRunning=$true } catch { }
if(-not $taskRunning) {
    if($Foreground) {
        Write-Host 'Keeping Ollama in this terminal. Leave it open while using the dashboard; cached models are reused.'
        & $taskConfig.executable serve
        exit $LASTEXITCODE
    }
    Start-Process -FilePath $taskConfig.executable -ArgumentList 'serve' -WindowStyle Hidden -RedirectStandardOutput (Join-Path $taskLogDir 'stdout.log') -RedirectStandardError (Join-Path $taskLogDir 'stderr.log') | Out-Null
    for($taskTry=0;$taskTry -lt 30;$taskTry++) {
        try { Invoke-RestMethod "$taskBaseUrl/api/version" -TimeoutSec 2 | Out-Null; $taskRunning=$true; break } catch { Start-Sleep -Seconds 1 }
    }
}
if(-not $taskRunning) { throw 'Ollama did not start. Inspect work\ollama_logs\stderr.log.' }
$taskVersion=(Invoke-RestMethod "$taskBaseUrl/api/version" -TimeoutSec 5).version
if($taskConfig.version -and $taskVersion -ne $taskConfig.version) { throw 'The running Ollama version differs from the configured runtime. Review the existing server before running.' }
if($PullModels -or $UpdateModels) {
    foreach($taskModel in @((Get-Content -LiteralPath (Join-Path $taskRoot 'config\model_roles.json') -Raw -Encoding UTF8 | ConvertFrom-Json).models | ForEach-Object { $_.tag })) {
        $taskInstalled=@((Invoke-RestMethod "$taskBaseUrl/api/tags" -TimeoutSec 10).models | ForEach-Object { $_.name })
        if($taskModel -in $taskInstalled -and -not $UpdateModels) {
            Write-Host "Reusing cached model $taskModel; no download requested."
            continue
        }
        $taskBuild=Get-Content -LiteralPath (Join-Path $taskRoot 'config\judge_build.json') -Raw -Encoding UTF8 | ConvertFrom-Json
        if($taskModel -eq $taskBuild.model_tag) {
            $taskRecipe=Join-Path $taskRoot 'config\PhiJudge.Modelfile'
            if($taskBuild.modelfile -ne 'PhiJudge.Modelfile' -or (Get-FileHash -LiteralPath $taskRecipe -Algorithm SHA256).Hash.ToLowerInvariant() -ne $taskBuild.modelfile_sha256) { throw 'Judge build recipe differs from its checked pin.' }
            if($taskBuild.base_model -notin $taskInstalled -or $UpdateModels) {
                & $taskConfig.executable pull $taskBuild.base_model
                if($LASTEXITCODE -ne 0) { throw 'Could not cache the original Phi base.' }
            }
            $taskBase=@((Invoke-RestMethod "$taskBaseUrl/api/tags" -TimeoutSec 10).models | Where-Object { $_.name -eq $taskBuild.base_model })
            if($taskBase.Count -ne 1 -or $taskBase[0].digest -ne $taskBuild.base_digest) { throw 'Phi base identity changed; review the pinned recipe before building.' }
            & $taskConfig.executable create $taskModel -f $taskRecipe
            if($LASTEXITCODE -ne 0) { throw 'Could not create the local judge definition from cached weights.' }
        } else {
            & $taskConfig.executable pull $taskModel
            if($LASTEXITCODE -ne 0) { throw "Could not download $taskModel. Existing downloads are retained." }
        }
    }
}
$taskCatalog=@((Invoke-RestMethod "$taskBaseUrl/api/tags" -TimeoutSec 10).models)
foreach($taskRole in (Get-Content -LiteralPath (Join-Path $taskRoot 'config\model_roles.json') -Raw -Encoding UTF8 | ConvertFrom-Json).models) {
    $taskActual=@($taskCatalog | Where-Object { $_.name -eq $taskRole.tag })
    if($taskActual.Count -ne 1 -or $taskActual[0].digest -ne $taskRole.digest) { throw "Model $($taskRole.tag) is missing or changed. Run -PullModels, or review an explicit policy update; inference is blocked." }
}
Write-Host "Ollama $taskVersion is running at $taskBaseUrl. Configured model cache: $($taskConfig.models_directory)"
Write-Host 'An already-running daemon retains its own startup environment. Restart it explicitly if changing the cache or local-only settings.'
& $taskConfig.executable list
