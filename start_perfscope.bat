@echo off
chcp 65001 >nul
title PerfScope v1.2 — Android 性能监测与投屏控制台
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
    echo [错误] 未检测到 Python 3，请先安装 Python 3.10+ 或改用免安装桌面客户端 PerfScope.exe。
    pause
    exit /b 1
)

python -c "import websockets" >nul 2>&1
if errorlevel 1 (
    echo 首次运行：正在安装依赖 websockets...
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [错误] 依赖安装失败，请检查网络或手动运行: pip install websockets
        pause
        exit /b 1
    )
)

echo Starting PerfScope Web Console...
python -m server.main --port 8765 --ws-port 8766
pause
