param([int]$Port = 0, [switch]$NoAutoStartRuntime,
      [ValidateSet('DEBUG','INFO','WARNING','ERROR')][string]$LogLevel='INFO',
      [string]$LogFile='results\logs\dashboard.log', [switch]$JsonLogs)
$ErrorActionPreference='Stop'
$taskRoot=Split-Path $PSScriptRoot -Parent
$taskPython=Join-Path $taskRoot '.venv\Scripts\python.exe'
if(-not (Test-Path -LiteralPath $taskPython)) { throw 'Project virtual environment is missing. Follow the Windows setup documentation.' }
if($Port -lt 0 -or $Port -gt 65535) { throw 'Port must be1–65535 when supplied.' }
Set-Location -LiteralPath $taskRoot
$taskArguments=@('-m','llmregression.dashboard','--log-level',$LogLevel)
if($Port) { $taskArguments+=@('--port',[string]$Port) }
if($LogFile) { $taskArguments+=@('--log-file',$LogFile) }
if($JsonLogs) { $taskArguments+='--json-logs' }
if($NoAutoStartRuntime) { $taskArguments+='--no-auto-start-runtime' }
Write-Host 'Keep this terminal running. The dashboard owns its local Ollama runtime; existing external runtimes are reused.'
& $taskPython @taskArguments
exit $LASTEXITCODE
