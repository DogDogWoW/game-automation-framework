$ErrorActionPreference = 'Stop'
& python -X utf8 -B (Join-Path $PSScriptRoot 'check_repository.py') --architecture
if ($LASTEXITCODE -ne 0) { throw '检查失败，请核对上面的文件和规则。' }
