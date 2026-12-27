# smoke_local.ps1 — 离线验收入口（逻辑在 smoke_local.py，避免 PS 编码问题）
# 用法：仓库根执行  .\scripts\smoke_local.ps1

$ErrorActionPreference = "Stop"
# 输出含中文/Å；重定向到文件时 Python 会退回 GBK 并抛 UnicodeEncodeError，强制 UTF-8
$env:PYTHONIOENCODING = "utf-8"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = "python" }

Write-Host "== Python ==" -ForegroundColor Cyan
& $py -c "import sys; print(sys.version)"
if ($LASTEXITCODE -ne 0) { throw "python failed" }

Write-Host "== Offline smoke ==" -ForegroundColor Cyan
& $py "$root\scripts\smoke_local.py"
if ($LASTEXITCODE -ne 0) { throw "smoke_local.py failed" }

Write-Host "== pytest sample ==" -ForegroundColor Cyan
& $py -m pytest tests/test_registry.py tests/test_structures.py -q --basetemp=.pytest_cache/smoke_tmp
if ($LASTEXITCODE -ne 0) { throw "pytest sample failed" }
# basetemp 验收通过就地清掉（conftest 也会自动清理，这里做双保险）
Remove-Item -Recurse -Force (Join-Path $root ".pytest_cache\smoke_tmp") -ErrorAction SilentlyContinue

Write-Host ""
Write-Host "SMOKE PASS - see MCP.md for client config" -ForegroundColor Green
