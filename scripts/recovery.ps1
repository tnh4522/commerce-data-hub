# Loaded by demo.ps1 only for its disposable automated project.
function Get-HubFingerprint {
    $query = @'
SELECT json_build_object(
    'checkpoint', (SELECT row_to_json(c) FROM ops.checkpoints c),
    'raw', (SELECT count(*) FROM raw.records),
    'quarantine', (SELECT count(*) FROM ops.quarantine),
    'checks', (SELECT count(*) FROM ops.reconciliation_runs),
    'accepted', (SELECT count(*) FROM raw.accepted_versions),
    'owners', (SELECT count(*) FROM raw.item_owners),
    'versions_sha256', (SELECT encode(sha256(convert_to(string_agg(row_to_json(v)::text, E'\n'
        ORDER BY source_type, source_id, source_updated_at), 'UTF8')), 'hex') FROM raw.accepted_versions v),
    'owners_sha256', (SELECT encode(sha256(convert_to(string_agg(row_to_json(o)::text, E'\n'
        ORDER BY item_id), 'UTF8')), 'hex') FROM raw.item_owners o),
    'net_cents', (SELECT sum(event_net_sales_cents) FROM mart.daily_sales)
);
'@
    Invoke-HubCompose exec -T postgres psql -XAt -U hub_admin -d commerce -v ON_ERROR_STOP=1 -c $query
}

function Assert-HubHash([string]$File, [string]$Expected) {
    if ((Get-FileHash -LiteralPath $File -Algorithm SHA256).Hash -ne $Expected) {
        throw "Checksum mismatch for $File"
    }
}

function Test-HubRestore($Databases, $Hashes, $Fingerprint) {
    # All Invoke-HubCompose calls below inherit this function's project, including cleanup.
    $restoreProject = $project + 'restore'
    $compose = @('compose', '-p', $restoreProject, '--env-file', '.env', '-f', 'docker-compose.yml',
                 '-f', 'scripts/benchmark.compose.yml', '-f', 'demo.yml', '-f', 'restore.yml')
    Write-Host "Restore project $restoreProject"
    @"
services:
  pipeline:
    image: $project-pipeline:latest
    pull_policy: never
    volumes:
      - ./restored-data:/app/data:ro
  mock-api:
    image: $project-mock-api:latest
    pull_policy: never
    volumes:
      - ./restored-data:/app/data:ro
  metabase:
    ports: !reset []
"@ | Set-Content -LiteralPath restore.yml -Encoding utf8
    $timer = [Diagnostics.Stopwatch]::StartNew()
    New-Item -ItemType Directory -Path restored-data | Out-Null
    foreach ($name in $Hashes.Keys) {
        Assert-HubHash "./backup/$name" $Hashes[$name]
        if (!$name.EndsWith('.dump')) {
            Copy-Item -LiteralPath "./backup/$name" -Destination restored-data
            Assert-HubHash "./restored-data/$name" $Hashes[$name]
        }
    }
    Invoke-HubCompose config --quiet
    try {
        # Empty volumes bootstrap the owners and hub_reader before restoring grants.
        Invoke-HubCompose up -d --wait postgres metabase-db
        foreach ($db in $Databases) {
            $file = $db.Name + '.dump'
            Invoke-HubCompose cp "./backup/$file" "$($db.Service):/tmp/$file"
            Invoke-HubCompose exec -T $db.Service pg_restore --exit-on-error --single-transaction -U $db.User -d $db.Name "/tmp/$file"
        }
        if ((Get-HubFingerprint) -cne $Fingerprint) { throw 'Restored publication differs from the backup point' }
        $report = (Invoke-HubCompose @tool check --acceptance --require-current --json) | ConvertFrom-Json
        if (!$report.passed -or $report.run_id -ne 5 -or $report.db_totals.net_sales_cents -ne 86250150) {
            throw 'Restored acceptance check failed'
        }
        Invoke-HubCompose up -d --wait mock-api metabase
        Test-HubMetabase restore
        if ((Get-HubFingerprint) -cne $Fingerprint) { throw 'Business data changed during verification' }
        Write-Host "Restore verified in $($timer.Elapsed.TotalSeconds.ToString('F3')) s"
    }
    finally {
        Invoke-HubCompose --profile tools down --volumes
    }
}

function Test-HubRecovery {
    if ($project -notmatch '^hubdemo[0-9a-f]{32}$' -or (Get-Location).Path -ne $demo) {
        throw 'Recovery requires an isolated demo'
    }
    # All one-shot writers have finished. Neither database publishes a host port.
    Invoke-HubCompose stop metabase mock-api
    $before = Get-HubFingerprint
    $state = $before | ConvertFrom-Json
    if ($state.checkpoint.run_id -ne 5 -or $state.net_cents -ne 86250150 -or
        $state.accepted -ne 10908 -or $state.owners -ne 16841 -or
        $state.raw -ne 10909 -or $state.quarantine -ne 1) { throw 'Invalid backup point' }
    Write-Host "Frozen publication $before"

    $databases = @(
        @{ Service='postgres'; User='hub_admin'; Name='commerce' },
        @{ Service='metabase-db'; User='metabase'; Name='metabaseappdb' }
    )
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $hashes = @{}
    New-Item -ItemType Directory -Path backup | Out-Null
    foreach ($db in $databases) {
        $file = $db.Name + '.dump'
        Invoke-HubCompose exec -T $db.Service pg_dump -Fc -U $db.User -d $db.Name -f "/tmp/$file"
        Invoke-HubCompose cp "$($db.Service):/tmp/$file" "./backup/$file"
        $hashes[$file] = (Get-FileHash -LiteralPath "./backup/$file").Hash
    }
    foreach ($name in 'orders.json', 'refunds.csv', 'manifest.json', 'dashboard-ids.json') {
        $hashes[$name] = (Get-FileHash -LiteralPath "./data/$name").Hash
        Copy-Item -LiteralPath "./data/$name" -Destination backup
        Assert-HubHash "./backup/$name" $hashes[$name]
    }
    Write-Host "Backup completed in $($timer.Elapsed.TotalSeconds.ToString('F3')) s"

    Copy-Item -LiteralPath './backup/commerce.dump' -Destination './broken.dump'
    Set-Content -LiteralPath './broken.dump' -Value 'truncated'
    try {
        Assert-HubHash './broken.dump' $hashes['commerce.dump']
        throw 'Corrupt copy was accepted'
    }
    catch {
        if ($_.Exception.Message -ne 'Checksum mismatch for ./broken.dump') { throw }
        Write-Host 'Corrupt copy rejected before restore'
    }
    try {
        Test-HubRestore $databases $hashes $before
    }
    finally {
        if ((Get-HubFingerprint) -cne $before) { throw 'Original publication changed' }
        foreach ($name in $hashes.Keys) {
            if (!$name.EndsWith('.dump')) { Assert-HubHash "./data/$name" $hashes[$name] }
        }
        Write-Host 'Original publication and files unchanged'
    }
}
