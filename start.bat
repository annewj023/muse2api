@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ==========================================
echo   MUSE2API Windows 本地服务启动器
echo ==========================================

set "VENV_PY=%~dp0.venv\Scripts\python.exe"
if exist "%VENV_PY%" goto check_deps

echo [1/3] 正在检测系统 Python 环境...
set "SYS_PY="
python -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>nul
if not errorlevel 1 set "SYS_PY=python"
if defined SYS_PY goto create_venv

py -3 -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>nul
if not errorlevel 1 set "SYS_PY=py -3"
if defined SYS_PY goto create_venv

echo [错误] 未检测到可用的 Python 3.10+ 环境。
echo 请先安装 Python 3.10 或更高版本，并勾选 Add Python to PATH。
pause
exit /b 1

:create_venv
echo [1/3] 正在创建 Python 虚拟环境 (.venv)...
%SYS_PY% -m venv .venv
if errorlevel 1 (
    echo [错误] 创建虚拟环境失败。
    pause
    exit /b 1
)

:check_deps
"%VENV_PY%" -c "import fastapi, uvicorn, pydantic, requests, websocket, multipart" >nul 2>nul
if not errorlevel 1 goto deps_ok

echo [2/3] 正在安装依赖包 (requirements.txt)...
"%VENV_PY%" -m pip install --upgrade pip
"%VENV_PY%" -m pip install -r requirements.txt
if errorlevel 1 (
    echo [错误] 依赖安装失败，请检查网络连接或 pip 源。
    pause
    exit /b 1
)
goto check_env

:deps_ok
echo [2/3] 依赖已就绪，跳过安装。

:check_env
if exist ".env" goto start_srv
if not exist ".env.example" goto start_srv
copy ".env.example" ".env" >nul
echo [提示] 已自动创建默认配置文件 .env

:start_srv
"%VENV_PY%" tools\ensure_port.py
if errorlevel 1 (
    echo.
    pause
    exit /b 1
)
echo [3/3] 正在启动 MUSE2API 服务...
echo 管理控制台默认地址: http://127.0.0.1:18610/admin
echo 按 Ctrl+C 可停止服务。
echo.

"%VENV_PY%" app.py
set "EXIT_CODE=%errorlevel%"
echo.
if not "%EXIT_CODE%"=="0" (
    echo [错误] 服务异常退出（退出码: %EXIT_CODE%），请检查上方日志输出。
) else (
    echo [提示] 服务已停止。
)
pause
endlocal
exit /b %EXIT_CODE%
