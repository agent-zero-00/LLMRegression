param(
    [string]$HostName = '127.0.0.1',
    [int]$Port = 5433,
    [string]$DatabaseName = 'llmregression',
    [string]$AdminRole = 'postgres',
    [string]$Psql = 'C:\Program Files\PostgreSQL\18\bin\psql.exe'
)
$ErrorActionPreference = 'Stop'
if ($DatabaseName -notmatch '^[a-z][a-z0-9_]*$' -or $AdminRole -notmatch '^[a-z][a-z0-9_]*$') { throw 'Use plain PostgreSQL identifiers.' }
Write-Host 'Connect as the database administrator. This creates a limited runtime role; existing evidence and the owner role are preserved.'
Write-Host 'After the grants succeed, use the prompted \password command to set the runtime password privately.'
$taskSqlPath = Join-Path $PSScriptRoot '..\config\runtime_grants.sql'
& $Psql -h $HostName -p $Port -U $AdminRole -d $DatabaseName -W -v ON_ERROR_STOP=1 -f $taskSqlPath
if ($LASTEXITCODE -ne 0) { throw 'Role setup failed; do not change DATABASE_URL yet.' }
& $Psql -h $HostName -p $Port -U $AdminRole -d $DatabaseName -W -c '\password llmregression_runtime'
if ($LASTEXITCODE -ne 0) { throw 'Runtime password was not configured.' }
Write-Host 'Keep the owner/migrator credentials private for db init. Update the application DATABASE_URL to use llmregression_runtime and set its DATABASE_PASSWORD privately.'
Write-Host 'Verify db status and db verify before restarting the dashboard. Do not run db init with the restricted runtime account.'
