param(
    [string]$RootDir = $PSScriptRoot,
    [int]$OpenCodePort = 4096,
    [int]$WorkspacePort = 8787,
    [switch]$NoVoice
)

$ErrorActionPreference = "Stop"
$RootDir = (Resolve-Path -LiteralPath $RootDir).Path
$RunDir = Join-Path $PSScriptRoot ".run"
$EdgeProfile = Join-Path $RunDir "edge-profile"
New-Item -ItemType Directory -Force -Path $RunDir, $EdgeProfile | Out-Null

Add-Type -AssemblyName System.Windows.Forms
Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class Win32Move {
    [DllImport("user32.dll", SetLastError = true)]
    public static extern bool MoveWindow(IntPtr hWnd, int X, int Y, int nWidth, int nHeight, bool bRepaint);
    [DllImport("user32.dll", SetLastError = true)]
    public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
    [DllImport("user32.dll")]
    public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
}
"@

function Save-Pid([string]$Name, [int]$ProcessId) {
    Set-Content -LiteralPath (Join-Path $RunDir "$Name.pid") -Value "$ProcessId" -Encoding ascii
}

function Wait-Http([string]$Url, [int]$TimeoutSec = 25) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $null = Invoke-WebRequest -Uri $Url -TimeoutSec 2 -UseBasicParsing
            return $true
        } catch {
            Start-Sleep -Milliseconds 300
        }
    }
    return $false
}

function Move-ProcessWindow([string[]]$ProcessNames, [datetime]$Since, [int]$X, [int]$Y, [int]$W, [int]$H, [int]$TimeoutSec = 15, [string]$TitleHint = "") {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        foreach ($pn in $ProcessNames) {
            $all = Get-Process -Name $pn -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne [IntPtr]::Zero }
            $target = $null
            if ($TitleHint) {
                $target = $all | Where-Object { $_.MainWindowTitle -match $TitleHint } | Sort-Object StartTime -Descending | Select-Object -First 1
            }
            if (-not $target) {
                $target = $all | Where-Object { $_.StartTime -ge $Since.AddSeconds(-2) } | Sort-Object StartTime -Descending | Select-Object -First 1
            }
            if (-not $target -and $pn -eq "WindowsTerminal") {
                $target = $all | Sort-Object StartTime -Descending | Select-Object -First 1
            }
            if ($target) {
                $hwnd = $target.MainWindowHandle
                for ($try = 0; $try -lt 3; $try++) {
                    [Win32Move]::ShowWindow($hwnd, 9) | Out-Null  # SW_RESTORE
                    [Win32Move]::MoveWindow($hwnd, $X, $Y, $W, $H, $true) | Out-Null
                    [Win32Move]::SetWindowPos($hwnd, [IntPtr]::Zero, $X, $Y, $W, $H, 0x0040) | Out-Null
                    Start-Sleep -Milliseconds 180
                }
                return $target.Id
            }
        }
        Start-Sleep -Milliseconds 250
    }
    return 0
}

# Screen working area (excludes taskbar)
$wa = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
$leftW = [int][Math]::Floor($wa.Width * 0.60)
$rightX = $wa.X + $leftW
$rightW = $wa.Width - $leftW
Write-Host "[cockpit] WorkingArea: $($wa.Width)x$($wa.Height) -> Left ${leftW}px | Right ${rightW}px"

# 0. Ensure 127.0.0.1:18080 SSH tunnel -> 5070:127.0.0.1:8080 is alive
$existing18080 = Get-NetTCPConnection -LocalPort 18080 -State Listen -ErrorAction SilentlyContinue
if (-not $existing18080) {
    $tunProc = Start-Process -FilePath "ssh" `
        -ArgumentList @("-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=30", "-L", "127.0.0.1:18080:127.0.0.1:8080", "5070") `
        -WindowStyle Hidden -PassThru
    Save-Pid "tunnel-18080" $tunProc.Id
    Start-Sleep -Milliseconds 800
    Write-Host "[cockpit] SSH tunnel 127.0.0.1:18080 -> 5070:8080 started (pid=$($tunProc.Id))"
} else {
    Write-Host "[cockpit] SSH tunnel :18080 already listening"
}

# 1. Start workspace_server.py
$wsScript = Join-Path $PSScriptRoot "workspace_server.py"
$wsProc = Start-Process -FilePath "python" `
    -ArgumentList @($wsScript, "--root", $RootDir, "--host", "127.0.0.1", "--port", "$WorkspacePort") `
    -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru
Save-Pid "workspace" $wsProc.Id
if (-not (Wait-Http "http://127.0.0.1:$WorkspacePort/api/health" 20)) {
    throw "workspace_server.py did not become ready on port $WorkspacePort"
}
Write-Host "[cockpit] workspace_server READY (pid=$($wsProc.Id)) -> http://127.0.0.1:$WorkspacePort"

# 2. Start opencode serve + Windows Terminal attached on left 0%-60%
$opencodeCmd = (Get-Command "opencode.cmd" -ErrorAction Stop).Source
$ocProc = Start-Process -FilePath $opencodeCmd `
    -ArgumentList @("serve", "--hostname", "127.0.0.1", "--port", "$OpenCodePort") `
    -WorkingDirectory $RootDir -WindowStyle Hidden -PassThru
Save-Pid "opencode-serve" $ocProc.Id
if (-not (Wait-Http "http://127.0.0.1:$OpenCodePort/global/health" 25)) {
    throw "opencode serve did not become ready on port $OpenCodePort"
}
Write-Host "[cockpit] opencode serve READY (pid=$($ocProc.Id)) -> http://127.0.0.1:$OpenCodePort"

$attachCmd = Join-Path $RunDir "attach-opencode.cmd"
@"
@echo off
chcp 65001 >nul
cd /d "$RootDir"
call "$opencodeCmd" attach "http://127.0.0.1:$OpenCodePort" --dir "$RootDir" --continue
"@ | Set-Content -LiteralPath $attachCmd -Encoding utf8

$nv3060Cmd = Join-Path $RunDir "nvtop-3060.cmd"
@"
@echo off
ssh -t 3060 "command -v nvtop >/dev/null 2>&1 && nvtop || watch -n 2 nvidia-smi"
"@ | Set-Content -LiteralPath $nv3060Cmd -Encoding ascii

$nv5070Cmd = Join-Path $RunDir "nvtop-5070.cmd"
@"
@echo off
ssh -t 5070 "command -v nvtop >/dev/null 2>&1 && nvtop || watch -n 2 nvidia-smi"
"@ | Set-Content -LiteralPath $nv5070Cmd -Encoding ascii

$tWt = Get-Date
$wtArgs = @(
    "-w", "voice-cockpit",
    "new-tab", "--title", "OpenCode", "cmd", "/k", "`"$attachCmd`"", ";",
    "split-pane", "-H", "-s", "0.35", "--title", "3060", "cmd", "/k", "`"$nv3060Cmd`"", ";",
    "split-pane", "-V", "-s", "0.50", "--title", "5070", "cmd", "/k", "`"$nv5070Cmd`"", ";",
    "move-focus", "up"
)
Start-Process -FilePath "wt.exe" -ArgumentList $wtArgs | Out-Null
Start-Sleep -Milliseconds 600
$wtPid = Move-ProcessWindow @("WindowsTerminal") $tWt $wa.X $wa.Y $leftW $wa.Height 15 "OpenCode|3060|5070"
if ($wtPid -gt 0) { Save-Pid "terminal" $wtPid }
Write-Host "[cockpit] OpenCode + dual nvtop pinned left (${leftW}x$($wa.Height), pid=$wtPid)"

# 3. Start Edge --app workspace on right 60%-100%
$edgeCandidates = @(
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe"
)
$edgeExe = $edgeCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $edgeExe) { throw "msedge.exe not found" }

$tEdge = Get-Date
$edgeProc = Start-Process -FilePath $edgeExe -ArgumentList @(
    "--app=http://127.0.0.1:$WorkspacePort",
    "--user-data-dir=`"$EdgeProfile`"",
    "--window-position=$rightX,$($wa.Y)",
    "--window-size=$rightW,$($wa.Height)",
    "--no-first-run",
    "--disable-extensions"
) -PassThru
$edgePid = Move-ProcessWindow @("msedge") $tEdge $rightX $wa.Y $rightW $wa.Height 15
if ($edgePid -gt 0) { Save-Pid "edge" $edgePid } elseif ($edgeProc) { Save-Pid "edge" $edgeProc.Id }
Write-Host "[cockpit] Edge workspace pinned right (${rightW}x$($wa.Height))"

# 4. Start voice_commander.py minimized
if (-not $NoVoice) {
    $voiceScript = Join-Path $PSScriptRoot "voice_commander.py"
    $env:OPENCODE_URL = "http://127.0.0.1:$OpenCodePort"
    $voiceProc = Start-Process -FilePath "python" `
        -ArgumentList @($voiceScript) `
        -WorkingDirectory $PSScriptRoot -WindowStyle Minimized -PassThru
    Save-Pid "voice" $voiceProc.Id
    Write-Host "[cockpit] voice_commander started minimized (pid=$($voiceProc.Id)) | Hold F9 to speak"
}

Write-Host "[cockpit] ALL READY. Run .\stop_cockpit.ps1 to clean up."
