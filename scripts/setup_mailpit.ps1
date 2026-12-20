# Local Windows x64 test inbox. Verify the official release before extraction.
$ErrorActionPreference = 'Stop'
$target = Join-Path $PSScriptRoot '..\instance\mailpit'
$archive = Join-Path $target 'mailpit-windows-amd64.zip'
$expected = '6a562cb4d37d5806fa024e0614de7513e0b132934d47bd9b249bed1ff31eced3'
New-Item -ItemType Directory -Path $target -Force | Out-Null
if (-not (Test-Path -LiteralPath $archive)) {
    Invoke-WebRequest -Uri 'https://github.com/axllent/mailpit/releases/download/v1.34.1/mailpit-windows-amd64.zip' -OutFile $archive
}
if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $expected) {
    throw 'Mailpit archive checksum mismatch. Check the download before running it.'
}
Expand-Archive -LiteralPath $archive -DestinationPath $target -Force
Write-Host 'Mailpit is ready. Run .\scripts\start_mailpit.ps1 from the project root.'
