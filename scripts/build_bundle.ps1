param(
    [string]$OutputDir = "",
    [string]$ArchivePath = ""
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptDir
if ([string]::IsNullOrWhiteSpace($OutputDir)) {
    $OutputDir = Join-Path $RepoRoot "dist\windows-x64"
}

Write-Host "==> Building gpui-frontend (release, Windows x64)"
cargo build --release --manifest-path (Join-Path $RepoRoot "gpui-frontend\Cargo.toml")

$BinSrc = Join-Path $RepoRoot "gpui-frontend\target\release\ndlocr-lite-alt.exe"
if (-not (Test-Path $BinSrc)) {
    throw "Release binary not found: $BinSrc"
}

if (Test-Path $OutputDir) {
    Remove-Item -Recurse -Force $OutputDir
}
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null

Copy-Item $BinSrc (Join-Path $OutputDir "ndlocr-lite-alt.exe")
Copy-Item (Join-Path $RepoRoot "README.md") (Join-Path $OutputDir "README.md")
Copy-Item (Join-Path $RepoRoot "LICENSE") (Join-Path $OutputDir "LICENSE")
Copy-Item (Join-Path $RepoRoot "THIRD_PARTY_LICENSES.md") (Join-Path $OutputDir "THIRD_PARTY_LICENSES.md")

$BridgeDst = Join-Path $OutputDir "py-bridge"
Copy-Item -Recurse (Join-Path $RepoRoot "py-bridge") $BridgeDst
Get-ChildItem -Path $BridgeDst -Recurse -Directory -Include "__pycache__","tests","*.egg-info" | Remove-Item -Recurse -Force

Write-Host "==> Built Windows bundle directory: $OutputDir"

if (-not [string]::IsNullOrWhiteSpace($ArchivePath)) {
    $ArchiveDir = Split-Path -Parent $ArchivePath
    if ($ArchiveDir -and -not (Test-Path $ArchiveDir)) {
        New-Item -ItemType Directory -Force -Path $ArchiveDir | Out-Null
    }
    if (Test-Path $ArchivePath) {
        Remove-Item -Force $ArchivePath
    }
    Compress-Archive -Path $OutputDir -DestinationPath $ArchivePath
    Write-Host "==> Created Windows archive: $ArchivePath"
}
