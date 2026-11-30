# Builds, packages and installs the VS Code extension.
#
#   install-extension.cmd                  into VS Code Insiders, or stable if Insiders is missing
#   install-extension.cmd -Editor code     into a specific editor (its command-line name)
#   install-extension.cmd -PackageOnly     only build the .vsix
param([string]$Editor, [switch]$PackageOnly)
$ErrorActionPreference = 'Stop'

if ($PackageOnly) {
    # no editor needed
} elseif (-not $Editor) {
    $Editor = 'code-insiders', 'code' |
        Where-Object { Get-Command $_ -ErrorAction SilentlyContinue } | Select-Object -First 1
    if (-not $Editor) { throw 'Neither code-insiders nor code is on PATH.' }
} elseif (-not (Get-Command $Editor -ErrorAction SilentlyContinue)) {
    throw "$Editor is not on PATH."
}

Push-Location (Join-Path (Split-Path $PSScriptRoot -Parent) 'vscode-extension')
try {
    # npm.cmd, not npm: npm.ps1 can be blocked by the execution policy
    foreach ($step in @('install', '--no-audit', '--no-fund'), @('run', 'compile'), @('run', 'package')) {
        Write-Host "npm $step"
        & npm.cmd @step
        if ($LASTEXITCODE) { throw "npm $step failed." }
    }
    if ($PackageOnly) { exit 0 }
    $pkg = Get-Content package.json -Raw | ConvertFrom-Json
    $vsix = "$($pkg.name)-$($pkg.version).vsix"
    Write-Host "Installing $vsix into $Editor"
    & $Editor --install-extension $vsix --force
    if ($LASTEXITCODE) { throw 'Extension install failed.' }
    Write-Host 'Done. In already open windows, run "Developer: Reload Window".'
} finally {
    Pop-Location
}
exit 0
