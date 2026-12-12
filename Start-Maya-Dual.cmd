@echo off
REM Defaults: UD-IQ1_M, Scheme A 11:29, --experts 5, --disk-skip-w 0.25, 128K ctx, low, 4K think, 16K max_tokens
REM Examples: Start-Maya-Dual.cmd --disk-skip-w 0   |   Start-Maya-Dual.cmd --disk-skip-w 0.20 --long-ctx
setlocal
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
python -u "%ROOT%\serve-maya-dual.py" %*
exit /b %ERRORLEVEL%
