@echo off
setlocal
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
python -u "%ROOT%\serve-basalt-qwen4.py" --stop
exit /b %ERRORLEVEL%
