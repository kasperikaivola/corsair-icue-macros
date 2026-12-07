# Builds dist\gkeys-lights-setup-<VERSION>.exe.
#
#   build-installer.cmd                  tests, extension, exes, installer
#   build-installer.cmd -InstallInno     also install Inno Setup (winget) if it is missing
#   build-installer.cmd -SkipInstaller   stop after the exes in dist\GKeys
#   build-installer.cmd -SkipTests
#
# Needs Python 3.14 and Node.js on PATH, and Inno Setup 6.3+ for the installer.
# A new installation starts with a copy of daemon\config.json as it is now.
param([switch]$InstallInno, [switch]$SkipInstaller, [switch]$SkipTests)
$ErrorActionPreference = 'Stop'

$root      = Split-Path $PSScriptRoot -Parent
$daemon    = Join-Path $root 'daemon'
$installer = Join-Path $root 'installer'
$build     = Join-Path $root 'build'
$dist      = Join-Path $root 'dist'
$app       = Join-Path $dist 'GKeys'
$version   = (Get-Content (Join-Path $root 'VERSION') -Raw).Trim()
if ($version -notmatch '^\d+\.\d+\.\d+$') { throw "VERSION must look like 1.2.3, not '$version'." }

function Find-Iscc {
    $found = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
    $folders = @(
        foreach ($hive in 'HKCU:\Software', 'HKLM:\SOFTWARE', 'HKLM:\SOFTWARE\WOW6432Node') {
            Get-ItemProperty "$hive\Microsoft\Windows\CurrentVersion\Uninstall\Inno Setup*" `
                -ErrorAction SilentlyContinue | Sort-Object DisplayVersion -Descending |
                ForEach-Object { $_.InstallLocation }
        }
        "$env:LOCALAPPDATA\Programs\Inno Setup 6"
        "${env:ProgramFiles(x86)}\Inno Setup 6"
        "$env:ProgramFiles\Inno Setup 6"
    )
    foreach ($folder in $folders) {
        if ($folder -and (Test-Path (Join-Path $folder 'ISCC.exe'))) {
            return Join-Path $folder 'ISCC.exe'
        }
    }
}

# Runs a windowed exe, which PowerShell would not wait for by itself.
function Invoke-Check($exe, $arguments, $log) {
    Remove-Item $log -ErrorAction SilentlyContinue
    $p = Start-Process -FilePath $exe -ArgumentList $arguments -PassThru
    $null = $p.Handle   # without this Windows PowerShell loses the exit code
    if (-not $p.WaitForExit(120000)) {
        $p.Kill()
        throw "$exe did not finish. See $log"
    }
    if ($p.ExitCode -ne 0) {
        if (Test-Path $log) { Get-Content $log -Tail 30 | Write-Host }
        throw "$exe failed with exit code $($p.ExitCode)."
    }
}

# Find the compiler first: no point building for minutes and then stopping.
$iscc = $null
if (-not $SkipInstaller) {
    $iscc = Find-Iscc
    if (-not $iscc -and $InstallInno) {
        Write-Host '== Installing Inno Setup'
        & winget install --id JRSoftware.InnoSetup --exact --source winget `
            --accept-source-agreements --accept-package-agreements
        if ($LASTEXITCODE) { throw 'winget could not install Inno Setup.' }
        $iscc = Find-Iscc
    }
    if (-not $iscc) {
        throw ('Inno Setup was not found. Run build-installer.cmd -InstallInno, or ' +
               '"winget install --id JRSoftware.InnoSetup -e", or use -SkipInstaller.')
    }
}

Write-Host "== Python build environment ($version)"
$venv   = Join-Path $build 'venv'
$python = Join-Path $venv 'Scripts\python.exe'
$stamp  = Join-Path $venv 'requirements.installed.txt'
$wanted = (Get-Content (Join-Path $installer 'requirements-build.txt') -Raw) +
          (Get-Content (Join-Path $daemon 'requirements.txt') -Raw)
if (-not (Test-Path $python)) {
    & python -m venv $venv
    if ($LASTEXITCODE) { throw 'Could not create the venv. Is Python 3.14 on PATH?' }
}
if (-not (Test-Path $stamp) -or (Get-Content $stamp -Raw) -ne $wanted) {
    & $python -m pip install --quiet --disable-pip-version-check `
        -r (Join-Path $installer 'requirements-build.txt')
    if ($LASTEXITCODE) { throw 'pip install failed.' }
    Set-Content $stamp $wanted -NoNewline
}

if (-not $SkipTests) {
    Write-Host '== Tests'
    Push-Location $daemon
    try {
        & $python -B -m unittest test_gui_model test_volume test_autostart test_daemon `
            test_arranger test_display_restore test_window_memory
        if ($LASTEXITCODE) { throw 'Tests failed.' }
    } finally {
        Pop-Location
    }
}

Write-Host '== VS Code extension'
& (Join-Path $PSScriptRoot 'install-extension.ps1') -PackageOnly
if ($LASTEXITCODE) { throw 'Packaging the extension failed.' }
$pkg  = Get-Content (Join-Path $root 'vscode-extension\package.json') -Raw | ConvertFrom-Json
$vsix = Join-Path $root "vscode-extension\$($pkg.name)-$($pkg.version).vsix"

Write-Host '== Executables'
$env:GKEYS_VERSION = $version
& $python -m PyInstaller (Join-Path $installer 'gkeys.spec') --noconfirm --clean `
    --log-level WARN --distpath $dist --workpath (Join-Path $build 'pyinstaller')
if ($LASTEXITCODE) { throw 'PyInstaller failed. Is the editor or daemon from dist\GKeys still running?' }

Write-Host '== Checking the executables'
$check = Join-Path $build 'check'
New-Item -ItemType Directory -Force $check | Out-Null
$config = Join-Path $check 'config.json'
Copy-Item (Join-Path $daemon 'config.json') $config -Force
$log = Join-Path $check 'daemon.log'
Invoke-Check (Join-Path $app 'gkeys-daemon.exe') `
    @('--check', '--config', "`"$config`"", '--log-file', "`"$log`"") $log
$log = Join-Path $check 'gui.log'
Invoke-Check (Join-Path $app 'gkeys-gui.exe') `
    @('--smoke', '--config', "`"$config`"", '--smoke-log', "`"$log`"") $log
Write-Host 'Daemon loads its config and the iCUE SDK; editor smoke test passed.'

if ($SkipInstaller) {
    Write-Host "Done: $app"
    exit 0
}

Write-Host "== Installer ($iscc)"
& $iscc /Qp "/DAppVersion=$version" "/DSourceDir=$app" "/DVsixFile=$vsix" "/DOutputDir=$dist" `
    (Join-Path $installer 'setup.iss')
if ($LASTEXITCODE) { throw 'Inno Setup failed.' }
Write-Host "Done: $(Join-Path $dist "gkeys-lights-setup-$version.exe")"
exit 0
