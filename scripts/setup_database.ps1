param(
    [string]$AdminUser = "postgres"
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$envPath = Join-Path $projectRoot ".env"

if (Test-Path -LiteralPath $envPath) {
    throw "A .env file already exists. Keep it unchanged and configure the database URL there, or move it aside before running setup."
}

$psqlCommand = Get-Command psql -ErrorAction SilentlyContinue
if ($psqlCommand) {
    $psqlPath = $psqlCommand.Source
} else {
    $psqlCandidates = Get-ChildItem -Path (Join-Path $env:ProgramFiles "PostgreSQL\*\bin\psql.exe") -ErrorAction SilentlyContinue
    $psqlPath = ($psqlCandidates | Sort-Object FullName | Select-Object -Last 1).FullName
}

if (-not $psqlPath -or -not (Test-Path -LiteralPath $psqlPath)) {
    throw "Could not find psql.exe. Install PostgreSQL command line tools or add PostgreSQL's bin folder to PATH."
}

$secureAdminPassword = Read-Host "PostgreSQL administrator password for '$AdminUser' (input is hidden)" -AsSecureString
$passwordPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureAdminPassword)
try {
    $env:PGPASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($passwordPointer)
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($passwordPointer)
    $secureAdminPassword.Dispose()
}

$random = [Security.Cryptography.RandomNumberGenerator]::Create()
$appPasswordBytes = New-Object byte[] 24
$keyBytes = New-Object byte[] 32
$random.GetBytes($appPasswordBytes)
$random.GetBytes($keyBytes)
$random.Dispose()
$appPassword = -join ($appPasswordBytes | ForEach-Object { $_.ToString("x2") })
$secretKey = -join ($keyBytes | ForEach-Object { $_.ToString("x2") })
$roleSql = @"
DO `$crossvault_setup`$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crossvault') THEN
        EXECUTE 'ALTER ROLE crossvault WITH LOGIN PASSWORD ''$appPassword''';
    ELSE
        EXECUTE 'CREATE ROLE crossvault LOGIN PASSWORD ''$appPassword''';
    END IF;
END
`$crossvault_setup`$;
"@

try {
    $roleSql | & $psqlPath -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -p 5432 -U $AdminUser -d postgres
    if ($LASTEXITCODE -ne 0) {
        throw "PostgreSQL could not create or update the CrossVault role. Check the administrator username and password."
    }

    $databaseExists = & $psqlPath -X -v ON_ERROR_STOP=1 -A -t -h 127.0.0.1 -p 5432 -U $AdminUser -d postgres -c "SELECT 1 FROM pg_database WHERE datname = 'crossvault';"
    if ($LASTEXITCODE -ne 0) {
        throw "Could not check whether the CrossVault database exists."
    }

    if ("$databaseExists".Trim() -ne "1") {
        "CREATE DATABASE crossvault OWNER crossvault;" | & $psqlPath -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -p 5432 -U $AdminUser -d postgres
        if ($LASTEXITCODE -ne 0) {
            throw "PostgreSQL could not create the CrossVault database."
        }
    } else {
        "ALTER DATABASE crossvault OWNER TO crossvault;" | & $psqlPath -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -p 5432 -U $AdminUser -d postgres
        if ($LASTEXITCODE -ne 0) {
            throw "PostgreSQL could not assign the CrossVault database to its app role."
        }
    }

    $envContents = @"
APP_NAME=CrossVault
APP_ENV=development
SECRET_KEY=$secretKey
DATABASE_URL=postgresql+psycopg://crossvault:$appPassword@localhost:5432/crossvault
"@
    [System.IO.File]::WriteAllText($envPath, $envContents, [System.Text.UTF8Encoding]::new($false))
    Write-Host "CrossVault database role and database are ready. Local settings were saved to .env."
} finally {
    Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
    $appPassword = $null
    $secretKey = $null
    $roleSql = $null
}
