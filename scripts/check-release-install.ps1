
[CmdletBinding()]
param([Parameter(Mandatory)][string]$Dist)

$ErrorActionPreference = 'Stop'
$distPath = (Resolve-Path -LiteralPath $Dist).Path
$work = Join-Path (Split-Path -Parent $distPath) ('install-smoke-' + [guid]::NewGuid().ToString('N'))
$previousPythonPath = $env:PYTHONPATH
$env:PYTHONPATH = $null
$env:PYTHONNOUSERSITE = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
New-Item -ItemType Directory -Path $work | Out-Null
Push-Location -LiteralPath $work
try {
    $artifacts = Get-ChildItem -LiteralPath $distPath -File | Where-Object { $_.Name -match '(\.whl|\.tar\.gz)$' }
    if (@($artifacts).Count -ne 2) { throw 'Expected one wheel and one sdist' }
    foreach ($archive in $artifacts) {
        $kind = if ($archive.Extension -eq '.whl') { 'wheel' } else { 'sdist' }
        $venv = Join-Path $work $kind
        python -m venv $venv
        if ($LASTEXITCODE -ne 0) { throw "Could not create the $kind environment" }
        $interpreter = Join-Path $venv 'Scripts/python.exe'
        & $interpreter -m pip --disable-pip-version-check install -c (Join-Path $distPath 'framework-requirements.lock') $archive.FullName
        if ($LASTEXITCODE -ne 0) { throw "$kind install failed" }
        & $interpreter -m pip check
        if ($LASTEXITCODE -ne 0) { throw "$kind dependency check failed" }
        $skills = Join-Path $work "$kind-skills"
        & (Join-Path $venv 'Scripts/game-automation.exe') skill --output $skills
        if ($LASTEXITCODE -ne 0) { throw "$kind Skill export failed" }
        & (Join-Path $venv 'Scripts/game-automation.exe') skill --output $skills
        if ($LASTEXITCODE -ne 0) { throw "$kind repeat Skill export failed" }
        $expected = Join-Path $PSScriptRoot '../skills/game-automation-framework'
        foreach ($file in Get-ChildItem -LiteralPath $expected -File -Recurse) {
            $relative = [IO.Path]::GetRelativePath($expected, $file.FullName)
            $copy = Join-Path $skills "game-automation-framework/$relative"
            if ((Get-FileHash -LiteralPath $copy).Hash -ne (Get-FileHash -LiteralPath $file.FullName).Hash) {
                throw "$kind Skill differs from source"
            }
        }
        & (Join-Path $venv 'Scripts/game-automation.exe') list_targets --schema
        if ($LASTEXITCODE -ne 0) { throw "$kind installed package smoke test failed" }
    }
} finally {
    Pop-Location
    $env:PYTHONPATH = $previousPythonPath
}
