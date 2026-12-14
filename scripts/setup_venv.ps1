param(
    [string]$UpstreamSource = "ndlocr-lite",
    [string]$VenvDir = ".\venv",
    [string]$PythonVersion = "3.12"
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptDir

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Error "uv is required. Install uv first: https://docs.astral.sh/uv/"
    exit 1
}

Write-Host "==> Creating venv at $VenvDir (Python $PythonVersion)"
uv venv --python $PythonVersion --clear $VenvDir

$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$TmpReq = [System.IO.Path]::GetTempFileName()

try {
    if ((Test-Path $UpstreamSource -PathType Container) -and (Test-Path (Join-Path $UpstreamSource "requirements.txt"))) {
        $ReqSrc = Join-Path $UpstreamSource "requirements.txt"
        Get-Content $ReqSrc | Where-Object { $_ -notmatch '^\s*(#|$|flet(\[|==|>=|<=|~=|!=|<|>|\s|$))' } | Set-Content $TmpReq
        uv pip install --python $VenvPython -r $TmpReq
        uv pip install --python $VenvPython --no-deps $UpstreamSource
    } else {
        uv pip install --python $VenvPython --no-deps $UpstreamSource
        & $VenvPython -c "from importlib.metadata import requires; [print(r) for r in (requires('ndlocr-lite') or []) if not r.split(';')[0].strip().lower().startswith('flet')]" | Set-Content $TmpReq
        uv pip install --python $VenvPython -r $TmpReq
    }

    $BridgeDir = Join-Path $RepoRoot "py-bridge"
    if (Test-Path $BridgeDir) {
        uv pip install --python $VenvPython --no-deps -e $BridgeDir
    }
} finally {
    Remove-Item -Force -ErrorAction SilentlyContinue $TmpReq
}

Write-Host "==> Done. Python executable: $VenvPython"
& $VenvPython --version
