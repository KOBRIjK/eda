# Run from the repository root. Never print the Compose environment or native diagnostics.
$ErrorActionPreference = 'Stop'
if ((Get-Location).Path -ne (Split-Path -Parent $PSScriptRoot)) {
    throw 'Run this script from the Eda project root.'
}

function Invoke-EdaCompose {
    param([string[]]$Arguments)
    $ErrorActionPreference = 'Continue'
    $output = & docker compose @Arguments 2>$null
    if ($LASTEXITCODE -ne 0) {
        throw "Docker Compose failed during $($Arguments[0]). Check the local stack."
    }
    return $output
}

$running = @(Invoke-EdaCompose -Arguments @('ps', '--services', '--status', 'running'))
if ($running -notcontains 'postgres') {
    throw 'Start the existing Eda database before migration.'
}
$services = @('pantry', 'meals', 'fatsecret', 'lavka') | Where-Object { $running -contains $_ }
Invoke-EdaCompose -Arguments @('build', 'pantry') | Out-Null
$previous = @(Get-ChildItem -LiteralPath './backups' -Filter 'eda-*.dump' -File -ErrorAction SilentlyContinue).Name
$attempted = $false
try {
    if ($services) {
        Invoke-EdaCompose -Arguments (@('stop') + $services) | Out-Null
    }
    # The backup service runs both pg_dump and pg_restore --list.
    $result = Invoke-EdaCompose -Arguments @('run', '--rm', 'backup')
    if (($result -join "`n") -notmatch '(?m)^Backup created: /backups/(eda-[0-9T-]+-[a-zA-Z0-9]+\.dump)\s*$') {
        throw 'Full backup was not confirmed. Migration cancelled.'
    }
    $file = $Matches[1]
    $dump = Get-Item -LiteralPath (Join-Path './backups' $file) -ErrorAction SilentlyContinue
    if ($previous -contains $file -or -not $dump -or $dump.Length -le 0) {
        throw 'No new full backup found. Migration cancelled.'
    }
    Write-Output 'New full backup verified.'
    $attempted = $true
    Invoke-EdaCompose -Arguments @('run', '--rm', '--no-deps', '-T', '--entrypoint', 'python',
        'access-admin', '/app/pantry/migrate_owner.py', '--after-backup')
}
finally {
    if ($services) {
        foreach ($service in $services) {
            if ($attempted) {
                # Never run the previous image against a possibly committed new schema.
                Invoke-EdaCompose -Arguments @('up', '-d', '--no-build', '--no-deps', '--wait', $service) | Out-Null
            } else {
                Invoke-EdaCompose -Arguments @('start', '--wait', $service) | Out-Null
            }
        }
    }
}
