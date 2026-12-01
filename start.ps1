$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

Write-Host "==========================================" -ForegroundColor Cyan
Write-Host "  MUSE2API Windows 本地服务启动器" -ForegroundColor Cyan
Write-Host "==========================================" -ForegroundColor Cyan

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Host "[错误] 未检测到 Python，请先安装 Python 3.10+ 并勾选 Add Python to PATH。" -ForegroundColor Red
    exit 1
}

$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Host "[1/3] 正在创建 Python 虚拟环境 (.venv)..." -ForegroundColor Yellow
    python -m venv .venv
}

& $venvPy -c "import fastapi, uvicorn, pydantic, requests, websocket, multipart" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "[2/3] 正在安装依赖包 (requirements.txt)..." -ForegroundColor Yellow
    & $venvPy -m pip install --upgrade pip
    & $venvPy -m pip install -r requirements.txt
} else {
    Write-Host "[2/3] 依赖已就绪，跳过安装。" -ForegroundColor Green
}

if (-not (Test-Path ".env") -and (Test-Path ".env.example")) {
    Copy-Item ".env.example" ".env"
    Write-Host "[提示] 已自动创建默认配置文件 .env" -ForegroundColor Yellow
}

& $venvPy tools\ensure_port.py
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

Write-Host "[3/3] 正在启动 MUSE2API 服务 (http://127.0.0.1:18610/admin)..." -ForegroundColor Green
& $venvPy app.py
