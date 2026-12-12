@echo off
REM Standalone Basalt v0.7.3 launcher for Qwen4-35B-A3B-NVFP4.basalt (RTX 5070)
REM Defaults: 512K ctx, 32K max output, 16K thinking (effort=high, loop=0), K8V4 KV, --vram-reserve-mib 356, :8080 + :8081
REM Examples:
REM   Start-Basalt-Qwen4.cmd --vram-reserve-mib 1024
REM   Start-Basalt-Qwen4.cmd --kv nvfp4 --vision dynamic
setlocal
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
python -u "%ROOT%\serve-basalt-qwen4.py" %*
exit /b %ERRORLEVEL%
