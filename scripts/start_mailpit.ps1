$ErrorActionPreference = 'Stop'
$exe = Join-Path $PSScriptRoot '..\instance\mailpit\mailpit.exe'
if (-not (Test-Path -LiteralPath $exe)) {
    throw 'Run .\scripts\setup_mailpit.ps1 first.'
}
# Keep both listeners private to this machine and avoid a persistent inbox database.
& $exe --listen 127.0.0.1:8025 --smtp 127.0.0.1:1025 --disable-version-check --smtp-disable-rdns
if ($LASTEXITCODE -ne 0) { throw 'Mailpit failed to start.' }
