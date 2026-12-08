@echo off
setlocal
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"

if "%~1"=="-h" goto :usage
if "%~1"=="--help" goto :usage

set "CONFIG_FILE=%ROOT%\.local\edge0.json"
if not exist "%CONFIG_FILE%" (
    echo [Edge0 Dual] Notice: "%CONFIG_FILE%" not found.
    echo Copy "examples\edge0.example.json" to ".local\edge0.json" and fill in your host/tail paths,
    echo or pass --config ^<file^> / CLI flags directly.
    echo.
)

echo ====================================================================
echo  Strata-Tunnel v0.5.1 - Edge0-145B Dual-Host Service + Monitor UI
echo  (Experimental: dual-host pipeline works, but PRISM-9 quality is not ideal)
echo ====================================================================
echo  Default OpenAI API : http://127.0.0.1:8081/v1
echo  Built-in Monitor   : http://127.0.0.1:8081/status
echo ====================================================================
echo.

python -u "%ROOT%\serve-edge0-dual.py" %*
exit /b %ERRORLEVEL%

:usage
python "%ROOT%\serve-edge0-dual.py" --help
exit /b %ERRORLEVEL%
