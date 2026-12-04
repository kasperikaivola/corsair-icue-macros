# Starts (or restarts) the G-key daemon. Creates the Python venv on first run.
#
#   run-daemon.cmd            start in the background, logging to daemon\gkeys.log
#   run-daemon.cmd -Console   run in this window with verbose logging (Ctrl+C stops it)
#   run-daemon.cmd -Stop      stop the background daemon
param([switch]$Console, [switch]$Stop)
$ErrorActionPreference = 'Stop'

$daemon = Join-Path (Split-Path $PSScriptRoot -Parent) 'daemon'
$script = Join-Path $daemon 'gkeys_daemon.py'
$venv   = Join-Path $daemon '.venv'
$logFile = Join-Path $daemon 'gkeys.log'
$cfg = Get-Content (Join-Path $daemon 'config.json') -Raw | ConvertFrom-Json
$url = "http://$($cfg.host):$($cfg.port)"

# Only ever touch Python processes running this repo's gkeys_daemon.py.
function Get-DaemonProcess {
    @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" | Where-Object {
        $_.CommandLine -and $_.CommandLine.IndexOf($script, [StringComparison]::OrdinalIgnoreCase) -ge 0
    })
}

function Test-Listening {
    [bool](Get-NetTCPConnection -State Listen -LocalPort $cfg.port -ErrorAction SilentlyContinue)
}

$python = Join-Path $venv 'Scripts\python.exe'
# An elevated daemon's command line is hidden from this (unelevated) script, so it may
# not be found by Get-DaemonProcess. Asking over HTTP (/quit) works either way.
$listening = Test-Listening
$running = Get-DaemonProcess
if ($listening -or $running) {
    Write-Host 'Stopping running daemon...'
    if (Test-Path $python) {
        & $python $script --stop 2>&1 | Out-Null
    }
    Get-DaemonProcess | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    for ($i = 0; $i -lt 20 -and ((Get-DaemonProcess) -or (Test-Listening)); $i++) {
        Start-Sleep -Milliseconds 250
    }
} elseif ($Stop) {
    Write-Host 'Daemon is not running.'
}
if ($Stop) { exit 0 }

$stamp  = Join-Path $venv 'requirements.installed.txt'
$reqs   = Join-Path $daemon 'requirements.txt'
if (-not (Test-Path $python)) {
    Write-Host 'Creating Python venv...'
    & python -m venv $venv
    if ($LASTEXITCODE) { throw 'Could not create the venv. Is Python 3.14 on PATH?' }
}
if (-not (Test-Path $stamp) -or (Get-Content $stamp -Raw) -ne (Get-Content $reqs -Raw)) {
    Write-Host 'Installing Python requirements...'
    & $python -m pip install --quiet --disable-pip-version-check -r $reqs
    if ($LASTEXITCODE) { throw 'pip install failed.' }
    Copy-Item $reqs $stamp
}

$listener = Get-NetTCPConnection -State Listen -LocalPort $cfg.port -ErrorAction SilentlyContinue |
    Select-Object -First 1
if ($listener) {
    throw "Port $($cfg.port) is already in use by process $($listener.OwningProcess). Stop it first."
}

if ($Console) {
    & $python $script -v
    exit $LASTEXITCODE
}

$runAdmin = $cfg.run_as_admin -eq $true
$startArgs = @{
    FilePath = (Join-Path $venv 'Scripts\pythonw.exe')
    WorkingDirectory = $daemon
    PassThru = $true
    ArgumentList = @("`"$script`"", '--log-file', "`"$logFile`"")
}
if ($runAdmin) { $startArgs['Verb'] = 'RunAs' }
$p = Start-Process @startArgs

$health = $null
for ($i = 0; $i -lt 40 -and ($runAdmin -or -not $p.HasExited); $i++) {
    Start-Sleep -Milliseconds 250
    try { $health = Invoke-RestMethod "$url/health" -TimeoutSec 2 } catch { continue }
    if ($health.connected) { break }
}
if (-not $health) { throw "Daemon did not start. See $logFile" }
Write-Host "Daemon running at $url"
if ($health.connected) {
    Write-Host "Keyboard: $($health.device), $(@($health.gkeys).Count) G-keys"
} else {
    Write-Warning 'No keyboard yet. Is iCUE running with the SDK enabled? The daemon connects once it is.'
}
exit 0
