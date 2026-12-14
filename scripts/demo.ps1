#Requires -Version 7.0
[CmdletBinding()]
param([switch]$Interactive, [switch]$Recovery)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
if ($Recovery -and $Interactive) { throw 'Recovery requires the automated API checks' }
if ($Recovery) { . "$PSScriptRoot/recovery.ps1" }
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
    $report = (Invoke-HubCompose @tool check --acceptance --json --record) | ConvertFrom-Json
    if ($report.run_id -ne $Run -or $report.db_totals.net_sales_cents -ne $Net -or
        $report.checkpoint_status -ne 'PASS' -or $report.snapshot_status -ne 'CURRENT') {
        throw "Unexpected publication for run $Run"
    }
    $checkpoint = "Published run_id=$Run upper=$($report.window_upper)"
    Write-Host "$checkpoint net_sales_cents=$Net check_id=$($report.check_id)"
    return $checkpoint
}

function Get-HubEvidence {
    $query = @'
SELECT json_build_object(
    'orders', (SELECT count(*) FROM stg.orders),
    'items', (SELECT count(*) FROM stg.order_items),
    'refunds', (SELECT count(*) FROM stg.refunds),
    'raw', (SELECT count(*) FROM raw.records),
    'quarantine', (SELECT count(*) FROM ops.quarantine),
    'reason', (SELECT error_code FROM ops.quarantine WHERE run_id = 4),
    'first_seen', (SELECT first_seen_run_id FROM raw.records WHERE source_id = 'REF900001'),
    'checkpoint', (SELECT row_to_json(c) FROM ops.checkpoints c WHERE source_name = 'commerce_hub')
);
'@
    $json = Invoke-HubCompose exec -T postgres psql -XAt -U hub_admin -d commerce -v ON_ERROR_STOP=1 -c $query
    Write-Host "$json"
    return $json | ConvertFrom-Json
}

function Test-HubMetabase([string]$Stage) {
    Invoke-HubCompose run --rm --no-deps -T -e HUB_DEMO_PASSWORD pipeline python -m tests.metabase_demo $Stage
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
    foreach ($file in 'Dockerfile', '.dockerignore', 'docker-compose.yml', 'pyproject.toml', 'requirements.txt') {
        Copy-Item -LiteralPath (Join-Path $root $file) -Destination $demo
    }
    foreach ($folder in 'commerce_hub', 'sql', 'dashboard', 'docker', 'scenarios', 'fixtures', 'tests') {
        $dest = New-Item -ItemType Directory -Path (Join-Path $demo $folder)
        Get-ChildItem -LiteralPath (Join-Path $root $folder) -File |
            Where-Object Extension -In '.py', '.sql', '.csv', '.json' |
            Copy-Item -Destination $dest.FullName
    }
    New-Item -ItemType Directory -Path "$demo/scripts", "$demo/data" | Out-Null
    Copy-Item -LiteralPath "$root/scripts/benchmark.compose.yml", "$root/scripts/benchmark.py" -Destination "$demo/scripts"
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

    if (!$Interactive) {
        $saved['HUB_DEMO_PASSWORD'] = [Environment]::GetEnvironmentVariable('HUB_DEMO_PASSWORD')
        $env:HUB_DEMO_PASSWORD = 'Demo1!' + [guid]::NewGuid().ToString('N')
        Invoke-HubCompose exec -T postgres createdb -U hub_admin commerce_fixture
        Test-HubMetabase setup
        Test-HubMetabase fixture
    }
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

    $prior = Get-HubEvidence
    if ($prior.raw -ne 10908 -or $prior.quarantine -ne 0 -or $prior.orders -ne 10000 -or
        $prior.items -ne 16841 -or $prior.refunds -ne 908) { throw 'Unexpected state before rejection' }
    # Only this command is expected to fail. Connectivity or process errors are not a pass.
    $rejected = & docker @compose @tool sync --refunds-csv /app/scenarios/over_refund.csv 2>&1
    if ($LASTEXITCODE -ne 1 -or "$rejected" -notmatch 'Sync FAILED: VALIDATION_ERROR .*REF900001') {
        throw "Unexpected rejection result (exit $LASTEXITCODE)"
    }
    Write-Host 'Run 4 rejected as expected (VALIDATION_ERROR)'
    $after = Test-HubPublication 3 86250150
    $rejectedState = Get-HubEvidence
    if ($before -ne $after -or $rejectedState.raw -ne 10909 -or $rejectedState.first_seen -ne 4 -or
        $rejectedState.quarantine -ne 1 -or $rejectedState.reason -ne 'VALIDATION_ERROR' -or
        $rejectedState.orders -ne $prior.orders -or $rejectedState.items -ne $prior.items -or
        $rejectedState.refunds -ne $prior.refunds) { throw 'Unexpected state after rejection' }
    if ($Interactive) {
        Read-Host 'Inspect run 4 and publication 3, then press Enter to restore the valid CSV' | Out-Null
    } else {
        Test-HubMetabase failure
    }

    # Use the verified original CSV again. The rejected file was a one-run override.
    $recovered = Invoke-HubSync 5 0 0 0 86250150
    $fixed = Get-HubEvidence
    if ($fixed.raw -ne 10909 -or $fixed.quarantine -ne 1 -or $fixed.checkpoint.run_id -ne 5) {
        throw 'Recovery lost evidence or did not advance the checkpoint'
    }
    if ($Interactive) {
        Read-Host 'Inspect publication 5, then press Enter to restart the services' | Out-Null
    } else {
        Test-HubMetabase recovery
    }
    Invoke-HubCompose stop
    Invoke-HubCompose up -d --wait postgres mock-api metabase
    if ($Interactive) {
        $endpoint = Invoke-HubCompose port metabase 3000
        Read-Host "Check http://$endpoint after restart, then press Enter to finish" | Out-Null
    } else {
        Test-HubMetabase restart
    }
    if ((Test-HubPublication 5 86250150) -ne $recovered) { throw 'Checkpoint changed after restart' }
    Write-Host 'Demo passed. Run 4 rejected, run 3 preserved, publication 5 verified after restart.'
    if ($Recovery) { Test-HubRecovery }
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
