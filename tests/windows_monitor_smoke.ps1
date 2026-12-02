# This upstream process uses the current Windows profile and a per-user global mutex.
$ErrorActionPreference = 'Stop'
if (-not $IsWindows -or $env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted' -or
    -not (Test-Path -LiteralPath $env:RUNNER_TEMP -PathType Container)) {
    throw 'This smoke test runs only on a disposable GitHub-hosted Windows runner.'
}

$appData = [Environment]::GetFolderPath([Environment+SpecialFolder]::LocalApplicationData)
$profilePath = [Environment]::GetFolderPath([Environment+SpecialFolder]::UserProfile)
if (-not $appData -or -not $profilePath -or
    (Test-Path -LiteralPath (Join-Path $appData 'AIUsageTracker')) -or
    (Test-Path -LiteralPath (Join-Path $profilePath '.opencode/auth.json')) -or
    (Test-Path -LiteralPath (Join-Path $profilePath '.codex/auth.json')) -or
    (Test-Path -LiteralPath (Join-Path $profilePath '.claude/.credentials.json')) -or
    (Get-Process -Name 'AIUsageTracker.Monitor' -ErrorAction SilentlyContinue)) {
    throw 'The disposable profile is not clean enough for a Monitor cold start.'
}
if ([Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners().Port |
    Where-Object { $_ -in 5000, 8765 }) {
    throw 'Monitor port 5000 or dashboard port 8765 is already in use.'
}
$existingMutex = $null
if ([Threading.Mutex]::TryOpenExisting("Global\AIUsageTracker_Monitor_$([Environment]::UserName)", [ref]$existingMutex)) {
    $existingMutex.Dispose()
    throw 'The Monitor startup mutex already exists.'
}

$dotnet = Get-Command dotnet -CommandType Application | Select-Object -First 1 -ExpandProperty Source
$dotnetRoot = Split-Path -Parent $dotnet
if (($(& (Join-Path $dotnetRoot 'dotnet.exe') --list-runtimes) -join "`n") -notmatch '(?m)^Microsoft\.AspNetCore\.App 10\.') {
    throw 'Microsoft.AspNetCore.App 10.x is required for the upstream Monitor.'
}

$work = Join-Path $env:RUNNER_TEMP ("aiusage-monitor-smoke-" + [guid]::NewGuid().ToString('N'))
New-Item -Path $work -ItemType Directory | Out-Null
$archive = Join-Path $work 'AIUsageTracker_v2.4.6_win-x64.zip'
$upstreamUrl = 'https://github.com/rygel/AIUsageTracker/releases/download/v2.4.6/AIUsageTracker_v2.4.6_win-x64.zip'
$expected = '2d747c43bf985d50e2219a4bcf24b00ba22a8b573c73c54f42540388d537bf96'
Invoke-WebRequest -Uri $upstreamUrl -OutFile $archive
if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $expected) {
    throw 'The public upstream Monitor archive does not match its pinned SHA-256.'
}

$upstream = Join-Path $work 'upstream'
Expand-Archive -LiteralPath $archive -DestinationPath $upstream
$monitorExe = @(Get-ChildItem -LiteralPath $upstream -File -Recurse -Filter 'AIUsageTracker.Monitor.exe')
if ($monitorExe.Count -ne 1 -or $monitorExe[0].Directory.Name -ne 'Monitor') {
    throw 'The pinned archive did not contain the expected Monitor executable layout.'
}
$monitorExe = $monitorExe[0]
$portable = $monitorExe.Directory.Parent.FullName

$sourceRoot = Split-Path -Parent $PSScriptRoot
$packageDir = Join-Path $work 'package'
$python = Get-Command python -CommandType Application | Select-Object -First 1 -ExpandProperty Source
$version = (Get-Content -LiteralPath (Join-Path $sourceRoot 'VERSION') -Raw).Trim()
& $python (Join-Path $sourceRoot 'tools/package_release.py') --output-dir $packageDir | Out-Null
if ($LASTEXITCODE) { throw 'Could not build the portable overlay.' }
$overlayDir = Join-Path $work 'overlay-release'
Expand-Archive -LiteralPath (Join-Path $packageDir "AIUsageTracker-Desktop-$version-windows-x64-overlay.zip") -DestinationPath $overlayDir
Get-ChildItem -LiteralPath (Join-Path $overlayDir 'overlay') -File |
    ForEach-Object { Copy-Item -LiteralPath $_.FullName -Destination $portable }

$days = @{}
foreach ($offset in -1..1) {
    $day = [DateTime]::Today.AddDays($offset).ToString('yyyy-MM-dd')
    $days[$day] = @{ codex = @{ 'gpt-smoke-fixture' = @{ tokens = 1234; input = 1000; output = 234; calls = 1 } } }
}
$history = Join-Path $work 'synthetic-history.json'
@{ days = $days; lastUpdated = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() } |
    ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $history -Encoding utf8

function Start-SmokeChild($FilePath, $WorkingDirectory, $Arguments = @(), $Extra = @{}) {
    $start = [Diagnostics.ProcessStartInfo]::new($FilePath)
    $start.WorkingDirectory = $WorkingDirectory
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.Environment.Clear()
    foreach ($setting in 'SystemRoot', 'WINDIR', 'ComSpec', 'Path', 'PATHEXT', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'USERNAME') {
        $value = [Environment]::GetEnvironmentVariable($setting)
        if ($value) { $start.Environment[$setting] = $value }
    }
    $start.Environment['TEMP'] = $work
    $start.Environment['TMP'] = $work
    $start.Environment['DOTNET_ROOT'] = $dotnetRoot
    $start.Environment['HTTP_PROXY'] = 'http://127.0.0.1:1'
    $start.Environment['HTTPS_PROXY'] = 'http://127.0.0.1:1'
    $start.Environment['ALL_PROXY'] = 'http://127.0.0.1:1'
    $start.Environment['NO_PROXY'] = 'localhost,127.0.0.1,::1'
    foreach ($setting in $Extra.Keys) { $start.Environment[$setting] = $Extra[$setting] }
    foreach ($argument in $Arguments) { $start.ArgumentList.Add($argument) }
    $process = [Diagnostics.Process]::Start($start)
    $null = $process.StandardOutput.BaseStream.CopyToAsync([IO.Stream]::Null)
    $null = $process.StandardError.BaseStream.CopyToAsync([IO.Stream]::Null)
    return $process
}

function Wait-SmokeEndpoint($Process, [int]$Port, $Path, $Description) {
    $deadline = [DateTime]::UtcNow.AddSeconds(45)
    while ([DateTime]::UtcNow -lt $deadline) {
        if ($Process.HasExited) { throw "$Description exited with code $($Process.ExitCode)." }
        try {
            $result = Invoke-WebRequest -Uri "http://127.0.0.1:$Port$Path" -NoProxy -MaximumRedirection 0 -TimeoutSec 2
        } catch {
            Start-Sleep -Milliseconds 300
            continue
        }
        if ($result.StatusCode -eq 200) {
            $owner = Get-NetTCPConnection -State Listen -LocalPort $Port -OwningProcess $Process.Id -ErrorAction SilentlyContinue
            if (-not $owner) { throw "$Description did not own the responding listener." }
            return $result.Content
        }
    }
    throw "$Description did not become ready on its expected endpoint."
}

function Stop-SmokeChild($Process) {
    if (-not $Process) { return }
    try {
        if (-not $Process.HasExited) {
            $Process.Kill($true)
            if (-not $Process.WaitForExit(10000)) { throw 'Smoke child did not exit.' }
        }
    } finally {
        $Process.Dispose()
    }
}

$monitor = $null
$dashboard = $null
try {
    $monitor = Start-SmokeChild $monitorExe.FullName $monitorExe.Directory.FullName
    $grouped = Wait-SmokeEndpoint $monitor 5000 '/api/usage/grouped' 'Upstream Monitor' | ConvertFrom-Json -AsHashtable
    if (-not $grouped.Contains('providers') -or $grouped.providers -isnot [Array]) {
        throw 'The upstream Monitor grouped quota response was missing its providers array.'
    }
    Write-Output 'Upstream Monitor v2.4.6 started from the verified package and served its grouped quota contract.'

    # Let upstream create its real schema, then prepare and protect old samples while it is stopped.
    $initialMonitor = $monitor
    $monitor = $null
    Stop-SmokeChild $initialMonitor
    $database = Join-Path $appData 'AIUsageTracker/usage.db'
    $archiveFixture = Join-Path $work 'monitor-archive-fixture.json'
    $archiveSmoke = Join-Path $PSScriptRoot 'smoke_monitor_archive.py'
    & $python -B $archiveSmoke prepare $database $archiveFixture --overlay $portable
    if ($LASTEXITCODE) { throw 'Could not prepare the native Monitor quota archive fixture.' }

    $monitor = Start-SmokeChild $monitorExe.FullName $monitorExe.Directory.FullName
    $grouped = Wait-SmokeEndpoint $monitor 5000 '/api/usage/grouped' 'Upstream Monitor with archival protection' | ConvertFrom-Json -AsHashtable
    # Cached startup schedules provider work. Queue a local refresh so the test never waits for the five-minute interval.
    $null = Invoke-WebRequest -Uri 'http://127.0.0.1:5000/api/refresh' -Method Post -NoProxy -MaximumRedirection 0 -TimeoutSec 5
    & $python -B $archiveSmoke verify $database $archiveFixture
    if ($LASTEXITCODE) { throw 'Monitor compaction did not preserve the native quota archive fixture.' }

    $updatePath = Join-Path $portable '.updates'
    New-Item -Path $updatePath -ItemType Directory | Out-Null
    '{"autoCheck":false}' | Set-Content -LiteralPath (Join-Path $updatePath 'preferences.json') -Encoding utf8
    $nonce = [guid]::NewGuid().ToString('N')
    $dashboard = Start-SmokeChild $python $portable @('-B', 'dashboard.py', '--managed-root', $portable, '--managed-nonce', $nonce) @{ AI_USAGE_TRACKER_HISTORY = $history }
    $page = Wait-SmokeEndpoint $dashboard 8765 '/' 'Packaged dashboard'
    if ($page -notmatch 'id="kpi-today"' -or $page -notmatch 'src="/logo.png"') {
        throw 'The bundled HTML did not serve the dashboard and its branding.'
    }
    $analytics = Wait-SmokeEndpoint $dashboard 8765 '/analytics.json' 'Packaged dashboard analytics' | ConvertFrom-Json -AsHashtable
    $today = @($analytics.days[-1].rows)
    if ($analytics.days.Count -ne 30 -or $today.Count -ne 1 -or $today[0].source_id -ne 'codex' -or
        $today[0].model -ne 'gpt-smoke-fixture' -or $today[0].tokens -ne 1234) {
        throw 'The packaged dashboard did not read the synthetic usage record.'
    }
    $end = [DateTime]::Today
    $startKey = $end.AddDays(-44).ToString('yyyy-MM-dd')
    $endKey = $end.ToString('yyyy-MM-dd')
    $calendarRoute = "/analytics.json?start=$startKey&end=$endKey"
    $calendar = Wait-SmokeEndpoint $dashboard 8765 $calendarRoute 'Packaged calendar analytics' | ConvertFrom-Json -AsHashtable
    if ($calendar.days.Count -ne 45 -or $calendar.days[0].date -ne $startKey -or $calendar.days[-1].date -ne $endKey) {
        throw 'The packaged dashboard did not return the requested calendar range.'
    }
    $chartScript = Wait-SmokeEndpoint $dashboard 8765 '/usage_charts.js' 'Packaged charts script'
    if ($chartScript -notmatch 'UsageCharts') {
        throw 'The packaged dashboard did not serve its chart code.'
    }
    $updates = Wait-SmokeEndpoint $dashboard 8765 '/updates/status' 'Packaged update status' | ConvertFrom-Json -AsHashtable
    if (!$updates.enabled -or $updates.current -ne $version -or $updates.autoCheck) {
        throw 'The packaged dashboard did not expose its managed version and preferences.'
    }
    $data = Wait-SmokeEndpoint $dashboard 8765 '/data.json' 'Packaged dashboard data' | ConvertFrom-Json -AsHashtable
    if (-not $data.Contains('quota_error') -or $data.quota_error -or $data.quotas.Count -ne $grouped.providers.Count) {
        throw 'The packaged dashboard could not consume the live upstream quota response.'
    }
    Write-Output 'Packaged dashboard served HTML, synthetic analytics, and the real Monitor quota response.'
} finally {
    foreach ($process in $dashboard, $monitor) {
        Stop-SmokeChild $process
    }
}
