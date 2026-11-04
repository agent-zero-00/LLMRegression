# Local recovery for the user's PostgreSQL 18 installation on port 5433.
# Run in an Administrator PowerShell window; the new password is prompted by psql.
$ErrorActionPreference = 'Stop'
$taskIdentity = [Security.Principal.WindowsIdentity]::GetCurrent()
$taskPrincipal = [Security.Principal.WindowsPrincipal]::new($taskIdentity)
if (-not $taskPrincipal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Open PowerShell using Run as administrator, then run this script again.'
}
$taskPgData = 'C:\Program Files\PostgreSQL\18\data'
$taskHba = Join-Path $taskPgData 'pg_hba.conf'
$taskConfig = Join-Path $taskPgData 'postgresql.conf'
$taskPsql = 'C:\Program Files\PostgreSQL\18\bin\psql.exe'
if (-not (Test-Path -LiteralPath $taskHba) -or -not (Test-Path -LiteralPath $taskPsql)) {
    throw 'Expected PostgreSQL 18 files were not found. No changes made.'
}
$taskPortLine = Get-Content -LiteralPath $taskConfig | Where-Object { $_ -match '^\s*port\s*=\s*5433\s*(#.*)?$' }
if (-not $taskPortLine) {
    throw 'This recovery script requires the verified PostgreSQL 18 installation on port 5433. No changes made.'
}
$taskOriginal = [IO.File]::ReadAllBytes($taskHba)
$taskBackup = $taskHba + '.recovery-' + [guid]::NewGuid().ToString('N') + '.bak'
[IO.File]::WriteAllBytes($taskBackup, $taskOriginal)
Write-Host "Authentication backup: $taskBackup"
Write-Host 'Temporarily allowing only postgres to connect to database postgres from 127.0.0.1.'
$taskHeader = [Text.Encoding]::UTF8.GetBytes("# Temporary password recovery; restored by script finally block.`r`nhost postgres postgres 127.0.0.1/32 trust`r`n")
$taskBody = $taskOriginal
if ($taskOriginal.Length -ge 3 -and $taskOriginal[0] -eq 239 -and $taskOriginal[1] -eq 187 -and $taskOriginal[2] -eq 191) {
    $taskBody = $taskOriginal[3..($taskOriginal.Length - 1)]
}
try {
    [IO.File]::WriteAllBytes($taskHba, [byte[]]($taskHeader + $taskBody))
    & $taskPsql -X -h 127.0.0.1 -p 5433 -U postgres -d postgres -w -c '\password postgres'
    if ($LASTEXITCODE -ne 0) { throw 'Password reset failed. Original authentication is being restored.' }
} finally {
    [IO.File]::WriteAllBytes($taskHba, $taskOriginal)
    if ([Convert]::ToBase64String([IO.File]::ReadAllBytes($taskHba)) -ne [Convert]::ToBase64String($taskOriginal)) {
        throw "Authentication restoration could not be verified. Restore the backup: $taskBackup"
    }
    Write-Host 'Original password authentication restored and byte-for-byte verified.'
}
Write-Host 'Now test the new password at the following prompt.'
& $taskPsql -X -h 127.0.0.1 -p 5433 -U postgres -d postgres -W -c 'SELECT current_user, current_setting(''port'') AS port;'
if ($LASTEXITCODE -ne 0) { throw 'New-password login failed. Authentication remains restored; repeat recovery if needed.' }
Write-Host 'Password reset and new-password login both succeeded. Keep your password private.'
