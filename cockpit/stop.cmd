@echo off
powershell -ExecutionPolicy Bypass -File "%~dp0stop_cockpit.ps1" %*
