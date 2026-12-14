#Requires -Version 7.0
[CmdletBinding()]
param([switch]$Interactive)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
if ((Get-Location).Path -ne $root -or !(Test-Path -LiteralPath "$root/commerce_hub/generate.py")) {
    throw "Run scripts/demo.ps1 from the repository root: $root"
}

$project = 'hubdemo' + [guid]::NewGuid().ToString('N')
$temp = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).Path
$demo = Join-Path $temp $project
$compose = @('compose', '-p', $project, '--env-file', '.env', '-f', 'docker-compose.yml',
             '-f', 'scripts/benchmark.compose.yml', '-f', 'demo.yml')
$tool = @('run', '--rm', '--no-deps', '-T', 'pipeline', 'python', '-m', 'commerce_hub')
$saved = @{}
$entered = $false
$started = $false

function Invoke-HubCompose {
    if ((Get-Location).Path -ne $demo) { throw 'Outside demo directory' }
    & docker @compose @args
    if ($LASTEXITCODE -ne 0) { throw "Compose failed ($LASTEXITCODE): $args" }
}

function Test-HubPublication([int]$Run, [long]$Net) {
    $lines = Invoke-HubCompose @tool check --acceptance
    $checkpoint = $lines | Select-String "^Published run_id=$Run upper=" | ForEach-Object Line
    $totals = $lines | Select-String '^DB totals: ' | ForEach-Object { $_.Line.Substring(11) | ConvertFrom-Json }
    if (!$checkpoint -or $totals.net_sales_cents -ne $Net) {
        throw "Unexpected publication for run $Run. $lines"
    }
    Write-Host "$checkpoint  net_sales_cents=$Net"
    return $checkpoint
}

function Invoke-HubSync([int]$Run, [int]$Raw, [int]$Orders, [int]$Refunds, [long]$Net) {
    $flags = @()
    if ($Run -eq 1) { $flags += '--full' }
    $result = Invoke-HubCompose @tool sync @flags
    Write-Host $result
    if ("$result" -notlike "*new_raw=$Raw published(orders=$Orders, refunds=$Refunds)*") {
        throw "Unexpected row counts for run $Run"
    }
    return Test-HubPublication $Run $Net
}

Write-Host "Demo project $project in $demo"
New-Item -ItemType Directory -Path $demo | Out-Null
try {
    # Copy only the project's build inputs. Do not import the user's .env or data directory.
    foreach ($file in 'Dockerfile', 'docker-compose.yml', 'pyproject.toml', 'requirements.txt') {
        Copy-Item -LiteralPath (Join-Path $root $file) -Destination $demo
    }
    foreach ($folder in 'commerce_hub', 'sql', 'dashboard', 'docker', 'scenarios', 'fixtures', 'tests') {
        $dest = New-Item -ItemType Directory -Path (Join-Path $demo $folder)
        Get-ChildItem -LiteralPath (Join-Path $root $folder) -File |
            Where-Object Extension -In '.py', '.sql', '.csv', '.json' |
            Copy-Item -Destination $dest.FullName
    }
    New-Item -ItemType Directory -Path "$demo/scripts", "$demo/data" | Out-Null
    Copy-Item -LiteralPath "$root/scripts/benchmark.compose.yml" -Destination "$demo/scripts"
    Copy-Item -LiteralPath "$root/.env.example" -Destination "$demo/.env"
    # Shell variables otherwise override --env-file, including DATABASE_URL.
    foreach ($line in (Get-Content -LiteralPath "$demo/.env")) {
        if ($line -match '^([A-Z_]+)=') {
            $key = $Matches[1]
            $saved[$key] = [Environment]::GetEnvironmentVariable($key)
            [Environment]::SetEnvironmentVariable($key, $null)
        }
    }
    @'
services:
  metabase:
    ports: !override
      - "127.0.0.1::3000"
    environment:
      MB_ANON_TRACKING_ENABLED: 'false'
      MB_LOAD_SAMPLE_CONTENT: 'false'
      JAVA_TOOL_OPTIONS: -Xmx512m
'@ | Set-Content -LiteralPath "$demo/demo.yml" -Encoding utf8

    Push-Location -LiteralPath $demo
    $entered = $true
    Invoke-HubCompose config --quiet
    $started = $true
    Invoke-HubCompose build pipeline mock-api
    Invoke-HubCompose @tool generate --data-dir /app/data --orders 10000 --seed 20261213
    Invoke-HubCompose up -d --wait postgres mock-api metabase
    $endpoint = Invoke-HubCompose port metabase 3000
    if ($endpoint -notmatch '^127\.0\.0\.1:\d+$') { throw "Unexpected port binding: $endpoint" }
    Write-Host "Metabase at http://$endpoint"

    $null = Invoke-HubSync 1 10903 10000 903 86270000
    if ($Interactive) {
        Read-Host "Create a temporary admin at http://$endpoint, skip data setup, then press Enter" | Out-Null
        Invoke-HubCompose run --rm --no-deps pipeline python dashboard/provision.py
        Read-Host 'View Sales Overview, then press Enter to rerun' | Out-Null
    }
    $null = Invoke-HubSync 2 0 0 0 86270000
    if ($Interactive) { Read-Host 'Refresh the dashboard, then press Enter to add refunds' | Out-Null }
    Invoke-HubCompose @tool add-late-refunds --data-dir /app/data --count 5 --seed 9999
    Start-Sleep -Seconds 2
    $before = Invoke-HubSync 3 5 0 5 86250150
    if ($Interactive) { Read-Host 'Inspect late refunds, then press Enter to submit the invalid batch' | Out-Null }

    # Only this command is expected to fail. Connectivity or process errors are not a pass.
    $rejected = & docker @compose @tool sync --refunds-csv /app/scenarios/over_refund.csv 2>&1
    if ($LASTEXITCODE -ne 1 -or "$rejected" -notmatch 'Sync FAILED: VALIDATION_ERROR .*REF900001') {
        throw "Unexpected rejection result: $rejected"
    }
    Write-Host "$rejected"
    $after = Test-HubPublication 3 86250150
    if ($before -ne $after) { throw 'Checkpoint changed after the rejected batch' }
    Write-Host 'Demo passed. Run 4 rejected, run 3 still published.'
    if ($Interactive) { Read-Host 'Inspect Data Operations, then press Enter to clean up' | Out-Null }
}
finally {
    try {
        if ($started) { Invoke-HubCompose --profile tools down --volumes --rmi local }
    }
    finally {
        if ($entered) { Pop-Location }
        foreach ($key in $saved.Keys) { [Environment]::SetEnvironmentVariable($key, $saved[$key]) }
    }
    $target = Get-Item -LiteralPath $demo -Force
    if ($target.FullName -ne (Join-Path $temp $project) -or $target.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw 'Unexpected demo directory, refusing cleanup'
    }
    Remove-Item -LiteralPath $target.FullName -Recurse -Force
}
