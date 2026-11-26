param([switch]$NoBrowser)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) {
    Write-Host "找不到 Python。请先安装 Python 3.10+ 并加入 PATH。" -ForegroundColor Red
    exit 1
}

& $python.Source -c "import fastapi, uvicorn, playwright, gemini_webapi" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "缺少依赖。请运行：" -ForegroundColor Yellow
    Write-Host "  python -m pip install -r requirements.txt"
    exit 1
}

$port = 8899
if ($env:ROUNDTABLE_PORT) { $port = [int]$env:ROUNDTABLE_PORT }
$url = "http://127.0.0.1:$port"

Write-Host ""
Write-Host "  Codex Roundtable" -ForegroundColor Cyan
Write-Host "  $url" -ForegroundColor Green
Write-Host "  工作区：$(Get-Location)" -ForegroundColor DarkGray
Write-Host "  按 Ctrl+C 停止服务" -ForegroundColor DarkGray
Write-Host ""

if (-not $NoBrowser) {
    Start-Process $url
}

$env:ROUNDTABLE_PORT = "$port"
& $python.Source "app.py"
