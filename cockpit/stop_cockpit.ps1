$ErrorActionPreference = "Continue"
$RunDir = Join-Path $PSScriptRoot ".run"

if (Test-Path -LiteralPath $RunDir) {
    Get-ChildItem -LiteralPath $RunDir -Filter "*.pid" | ForEach-Object {
        $name = $_.BaseName
        $raw = (Get-Content -LiteralPath $_.FullName -ErrorAction SilentlyContinue | Select-Object -First 1).Trim()
        if ($raw -match '^\d+$') {
            Write-Host "[stop] Stopping $name (PID $raw)..."
            cmd /c "taskkill /PID $raw /T /F >nul 2>&1"
        }
        Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue
    }
    Remove-Item -LiteralPath (Join-Path $RunDir "attach-opencode.cmd") -Force -ErrorAction SilentlyContinue
}

# Fallback: also kill any stale listeners on 8787 / 4096 / 18080
foreach ($port in @(8787, 4096, 18080)) {
    Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | ForEach-Object {
        $pidToKill = $_.OwningProcess
        if ($pidToKill -gt 0) {
            Write-Host "[stop] Cleaning listener on port $port (PID $pidToKill)..."
            cmd /c "taskkill /PID $pidToKill /T /F >nul 2>&1"
        }
    }
}

Write-Host "[stop] Done."
