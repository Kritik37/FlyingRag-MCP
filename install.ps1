param(
    [string]$HomeDir = (Join-Path $env:LOCALAPPDATA 'FlyingRAG'),
    [string]$Python = 'python',
    [string]$VenvPath = (Join-Path $PSScriptRoot '.venv')
)

$ErrorActionPreference = 'Stop'
$runtime = Join-Path $VenvPath 'Scripts/python.exe'
if (!(Test-Path -LiteralPath $runtime)) {
    & $Python -m venv $VenvPath
    if ($LASTEXITCODE) { throw 'Virtual environment creation failed' }
}
& $runtime -c 'import sys; sys.exit(0 if sys.version_info[:2] in ((3, 12), (3, 13)) else 1)'
if ($LASTEXITCODE) { throw 'Choose Python 3.12 or 3.13 and a compatible virtual environment' }
& $runtime -m pip install $PSScriptRoot | Out-Host
if ($LASTEXITCODE) { throw 'Package installation failed' }
& $runtime -m pip check | Out-Host
if ($LASTEXITCODE) { throw 'Dependency check failed' }
& (Join-Path $VenvPath 'Scripts/flying-rag-mcp.exe') --init $HomeDir
if ($LASTEXITCODE) { throw 'Configuration setup failed' }
