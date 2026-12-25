param(
    [string]$ReferencePath,
    [ValidateSet('relay', 'single-matched', 'single-reference')][string]$Mode = 'relay',
    [ValidateSet('local', 'tcp-loopback')][string]$Transport = 'local',
    [ValidateSet('global', 'stage')][string]$CacheScope = 'global',
    [ValidateSet('full', 'stage')][string]$MemoryScope = 'full',
    [ValidateRange(1,640)][int]$ExpertCacheSlots = 128,
    [switch]$PassThru
)

$ErrorActionPreference = 'Stop'
if ((Get-Location).ProviderPath -ne $PSScriptRoot) { throw "Run from $PSScriptRoot" }
if ($Mode -ne 'relay' -and $Transport -ne 'local') { throw 'TCP transport requires relay mode' }
if (-not $ReferencePath) {
    $ReferencePath = Get-ChildItem 'artifacts\qwen-iq3-parity\*\parity.json' -File | Sort-Object FullName -Descending |
        Where-Object { (Get-Content -LiteralPath $_.FullName -Raw | ConvertFrom-Json).status -eq 'match' } | Select-Object -First 1 -ExpandProperty FullName
}
if (-not $ReferencePath) { throw 'Run the same-card parity test first or pass -ReferencePath' }
$reference = Get-Content -LiteralPath $ReferencePath -Raw | ConvertFrom-Json
if ($reference.status -ne 'match' -or $reference.version -ne '0.1.69' -or $reference.requested_tokens -ne 32 -or $reference.arms.unsplit.tokens.Count -ne 32) { throw 'Invalid Qwen reference report' }
$engine = (Get-Item 'artifacts\shm-engine\strata.exe').FullName
$bridge = (Get-Item 'artifacts\shm-tools\strata_bridge.exe').FullName
$workerArgs = [string[]]$reference.common_args.Clone()
if ($ExpertCacheSlots -gt 128 -and ($Mode -ne 'relay' -or $MemoryScope -ne 'stage')) { throw 'The larger cache is for trimmed SHM workers only' }
function Set-WorkerOption([string]$Name, [string]$Value) {
    $index = [array]::IndexOf($workerArgs, $Name)
    if ($index -lt 0 -or $index + 1 -ge $workerArgs.Count) { throw "Missing option: $Name" }
    $workerArgs[$index + 1] = $Value
}
if ($Mode -ne 'single-reference') {
    Set-WorkerOption '--resident-budget-gib' '10'
    Set-WorkerOption '--expert-cache' ([string]$ExpertCacheSlots)
    Set-WorkerOption '--pool-workers' '2'
    Set-WorkerOption '--prefill' '64'
}
$cut = 24
$rowBytes = 51216
$steps = $reference.prompt_ids.Count + $reference.requested_tokens - 1
$totalBytes = [long]$steps * $rowBytes
$free = [math]::Round((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1MB, 1)
$minFree = if ($Mode -eq 'single-reference') { 40 } else { 28 }
if ($free -lt $minFree) { throw "At least $minFree GiB free RAM needed for $Mode; currently $free GiB" }
$run = [guid]::NewGuid().ToString('N')
$dir = Join-Path $PSScriptRoot ('artifacts\qwen-shm-relay\' + [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss-fff'))
$null = New-Item -ItemType Directory -Path $dir -Force
$nodes = [ordered]@{}
$report = [ordered]@{ status = 'running'; mode = $Mode; transport = $(if ($Mode -eq 'relay') { $Transport }); cache_scope = $(if ($Mode -eq 'relay') { $CacheScope }); memory_scope = $(if ($Mode -eq 'relay') { $MemoryScope }); run = $run; reference = (Get-Item -LiteralPath $ReferencePath).FullName; model_revision = $reference.model_revision;
    worker = $engine; worker_sha256 = (Get-FileHash $engine).Hash; worker_args = $workerArgs; physical_gpu = ((& nvidia-smi -i 0 --query-gpu=name,driver_version,memory.free --format=csv,noheader) -join '');
    free_ram_gib_at_start = $free; cut = $(if ($Mode -eq 'relay') { $cut }); prompt_ids = $reference.prompt_ids; pids = [ordered]@{}; summaries = [ordered]@{} }

function Start-Node([string]$Role, [string]$Exe, [string[]]$Arguments) {
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $Exe
    $info.Arguments = ($Arguments | ForEach-Object { '"' + $_ + '"' }) -join ' '
    $info.WorkingDirectory = $PSScriptRoot
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    if ($Role -notlike 'bridge*') {
        foreach ($key in @($info.EnvironmentVariables.Keys)) { if ($key -like 'STRATA_*') { $info.EnvironmentVariables.Remove($key) } }
        foreach ($item in $reference.environment.PSObject.Properties) { $info.EnvironmentVariables[$item.Name] = [string]$item.Value }
        if ($Role -ne 'single') {
            $info.EnvironmentVariables['STRATA_TUNNEL_RUN'] = $run
            $info.EnvironmentVariables['STRATA_TUNNEL_ROLE'] = $Role
            $info.EnvironmentVariables['STRATA_TUNNEL_CUT'] = [string]$cut
            $info.EnvironmentVariables['STRATA_TUNNEL_CACHE_SCOPE'] = $CacheScope
            $info.EnvironmentVariables['STRATA_TUNNEL_MEMORY_SCOPE'] = $MemoryScope
        }
        $info.EnvironmentVariables['PATH'] = (Split-Path $reference.engine) + ';$($env:CUDA_PATH)\bin;' + $env:PATH
    }
    $process = [Diagnostics.Process]::Start($info)
    $nodes[$Role] = @{ proc = $process; errors = $process.StandardError.ReadToEndAsync(); lines = [Collections.Generic.List[string]]::new(); rest = $null }
    $report.pids[$Role] = $process.Id
    Write-Host "Started $Role PID $($process.Id)"
}

function Wait-Ready([string]$Role, [string]$Marker) {
    $node = $nodes[$Role]
    $deadline = [DateTime]::UtcNow.AddMinutes(5)
    do {
        $pending = $node.proc.StandardOutput.ReadLineAsync()
        if (-not $pending.Wait([int][math]::Max(0, ($deadline - [DateTime]::UtcNow).TotalMilliseconds))) { throw "$Role timed out before $Marker" }
        $line = $pending.GetAwaiter().GetResult()
        if ($null -eq $line) { throw "$Role exited before $Marker; see $Role.stderr.log" }
        $node.lines.Add($line)
        if ($Role -eq 'bridge-tail' -and $line -match '^BRIDGE_LISTENING (\d+)$') {
            $node.rest = $node.proc.StandardOutput.ReadToEndAsync()
            Write-Host $line
            return [int]$Matches[1]
        }
        if ($line -eq $Marker -or ($Role -eq 'single' -and $line -match '^READY ')) {
            if ($Role -like 'bridge*' -or $Role -eq 'tail') { $node.rest = $node.proc.StandardOutput.ReadToEndAsync() }
            Write-Host $line
            return
        }
    } while ($true)
}

try {
    if ($Mode -eq 'relay') { $report.before_load_gpu_used_mib = [int](& nvidia-smi -i 0 --query-gpu=memory.used --format=csv,noheader,nounits) }
    $startup = [Diagnostics.Stopwatch]::StartNew()
    if ($Mode -eq 'relay') {
        if ($Transport -eq 'tcp-loopback') {
            Start-Node 'bridge-tail' $bridge @('tcp-listen', $run, '0')
            $port = Wait-Ready 'bridge-tail' 'BRIDGE_LISTENING'
            Start-Node 'bridge-head' $bridge @('tcp-connect', $run, ([string]$port))
            Wait-Ready 'bridge-head' 'BRIDGE_READY'
        } else {
            Start-Node 'bridge' $bridge @('local', $run)
            Wait-Ready 'bridge' 'BRIDGE_READY'
        }
        Start-Node 'tail' $engine $workerArgs
        Wait-Ready 'tail' "SHM_READY tail $($report.pids.tail) 24 48 $rowBytes"
        Start-Node 'head' $engine $workerArgs
        Wait-Ready 'head' "SHM_READY head $($report.pids.head) 0 24 $rowBytes"
        if ($report.pids.head -eq $report.pids.tail) { throw 'Expected two different engine PIDs' }
        $active = $nodes.head
    } else {
        Start-Node 'single' $engine $workerArgs
        Wait-Ready 'single' 'READY'
        $active = $nodes.single
    }
    $startup.Stop()
    if ($Mode -eq 'relay') { $report.ready_gpu_used_mib = [int](& nvidia-smi -i 0 --query-gpu=memory.used --format=csv,noheader,nounits) }
    $request = "GEN $($reference.requested_tokens) temperature=0 " + ($reference.prompt_ids -join ',')
    $arrivals = [Collections.Generic.List[double]]::new()
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $active.proc.StandardInput.WriteLine($request)
    $active.proc.StandardInput.Flush()
    do {
        $pending = $active.proc.StandardOutput.ReadLineAsync()
        $remaining = [int][math]::Max(0, 300000 - $timer.Elapsed.TotalMilliseconds)
        if (-not $pending.Wait($remaining)) { throw "$Mode timed out streaming tokens" }
        $line = $pending.GetAwaiter().GetResult()
        $elapsed = $timer.Elapsed.TotalMilliseconds
        if ($null -eq $line -or $line -match '^ERR( |$)') { throw "Unexpected $Mode response: $line" }
        $active.lines.Add($line)
        if ($line -match '^T \d+$') { $arrivals.Add($elapsed) }
    } until ($line -match '^(DONE |SHM_DONE head )')
    if ($Mode -ne 'relay' -and $line -notmatch '^DONE 32 \d+ [\d.]+ [\d.]+ length 0 0 ') { throw "Incomplete or drafted single-engine run: $line" }
    $active.proc.StandardInput.Close()
    $active.rest = $active.proc.StandardOutput.ReadToEndAsync()
    $deadline = [DateTime]::UtcNow.AddMinutes(5)
    foreach ($role in $nodes.Keys) {
        $node = $nodes[$role]
        if (-not $node.proc.WaitForExit([int][math]::Max(0, ($deadline - [DateTime]::UtcNow).TotalMilliseconds))) { throw "$role timed out during relay" }
        if ($node.proc.ExitCode -ne 0) { throw "$role exited $($node.proc.ExitCode); see $role.stderr.log" }
        foreach ($line in ($node.rest.GetAwaiter().GetResult() -split '\r?\n')) { if ($line) { $node.lines.Add($line) } }
        $node.rest = $null
    }
    if ($Mode -eq 'relay') {
        $bridgeSummary = "BRIDGED $steps $totalBytes"
        $expectedSummary = @{ bridge = $bridgeSummary; 'bridge-head' = $bridgeSummary; 'bridge-tail' = $bridgeSummary;
            head = "SHM_DONE head $($report.pids.head) 0 24 24 $steps $totalBytes"; tail = "SHM_DONE tail $($report.pids.tail) 24 48 24 $steps $totalBytes" }
        foreach ($role in $nodes.Keys) {
            if (-not $nodes[$role].lines.Contains($expectedSummary[$role])) { throw "Missing observed layer/frame counts for $role" }
            $report.summaries[$role] = $expectedSummary[$role]
            Write-Host $expectedSummary[$role]
        }
        $report.expert_cache = [ordered]@{}
        $report.stage_allocations = [ordered]@{}
        [long]$decodeBytes = 0
        foreach ($role in 'head', 'tail') {
            $memory = @($nodes[$role].lines | Where-Object { $_ -like 'SHM_MEMORY *' })
            if ($memory.Count -ne 1 -or $memory[0] -notmatch '^SHM_MEMORY (\d+) (\d+) (\d+) (\d+) (\d+) (\d+) (\d+)$') { throw "Missing allocation counts from $role" }
            $allocation = [ordered]@{ begin = [int]$Matches[1]; end = [int]$Matches[2]; weight_arena_bytes = [long]$Matches[3]; projection_allocated_bytes = [long]$Matches[4]; session_bytes = [long]$Matches[5]; qsa_layers = [int]$Matches[6]; gdn_layers = [int]$Matches[7] }
            $lo = if ($MemoryScope -eq 'stage' -and $role -eq 'tail') { $cut } else { 0 }
            $hi = if ($MemoryScope -eq 'stage' -and $role -eq 'head') { $cut } else { 48 }
            if ($allocation.begin -ne $lo -or $allocation.end -ne $hi -or ($allocation.qsa_layers + $allocation.gdn_layers) -ne ($hi - $lo)) { throw "Unexpected physical session bounds for $role" }
            $report.stage_allocations[$role] = $allocation
            $inventory = @($nodes[$role].lines | Where-Object { $_ -like 'SHM_CACHE *' })
            $reads = @($nodes[$role].lines | Where-Object { $_ -like 'SHM_FILE_BYTES *' })
            if ($inventory.Count -ne 1 -or $inventory[0] -notmatch '^SHM_CACHE (\d+) (\d+) (\d+) (\d+) (\d+)$') { throw "Missing cache inventory from $role" }
            $counts = [ordered]@{ gpu_owned = [int]$Matches[1]; gpu_foreign = [int]$Matches[2]; ram_owned = [int]$Matches[3]; ram_foreign = [int]$Matches[4]; ram_bytes = [long]$Matches[5] }
            if ($counts.gpu_owned -eq 0 -or $counts.ram_owned -eq 0 -or ($CacheScope -eq 'stage' -and ($counts.gpu_foreign -ne 0 -or $counts.ram_foreign -ne 0))) { throw "Invalid actual expert residency in $role ($CacheScope)" }
            if ($reads.Count -ne 1 -or $reads[0] -notmatch '^SHM_FILE_BYTES(?: \d+)+$') { throw "Missing per-position file byte counts from $role" }
            $positions = [long[]]($reads[0].Substring(15) -split ' ')
            if ($positions.Count -ne $steps) { throw "Wrong file counter length in $role" }
            $counts.decode_file_bytes = [long](($positions[$reference.prompt_ids.Count..($steps - 1)] | Measure-Object -Sum).Sum)
            $decodeBytes += $counts.decode_file_bytes
            $report.expert_cache[$role] = $counts
        }
        $report.decode_expert_file_bytes_per_token = $decodeBytes / [double]($reference.requested_tokens - 1)
    }
    $actual = @($active.lines | ForEach-Object { if ($_ -match '^T (\d+)$') { [int]$Matches[1] } })
    $expected = $reference.arms.unsplit.tokens
    $report.tokens = $actual
    $report.first_mismatch = $null
    if ($actual.Count -ne $expected.Count) { throw "Expected $($expected.Count) tokens, received $($actual.Count)" }
    for ($index = 0; $index -lt $expected.Count; $index++) {
        if ($actual[$index] -ne $expected[$index]) {
            $report.first_mismatch = @{ position = $index + 1; expected = $expected[$index]; received = $actual[$index] }
            throw "Token mismatch at position $($index + 1)"
        }
    }
    $span = $arrivals[$arrivals.Count - 1] - $arrivals[0]
    if ($arrivals.Count -ne $actual.Count -or $span -le 0) { throw 'Invalid output timing sample' }
    $report.timing = [ordered]@{ load_to_ready_s = $startup.Elapsed.TotalSeconds; ttft_ms = $arrivals[0];
        output_arrival_ms = $arrivals.ToArray(); decode_ms_per_token = $span / ($actual.Count - 1); decode_tokens_s = 1000 * ($actual.Count - 1) / $span }
    $report.status = 'match'
    Write-Host "PASS: $($actual.Count) tokens match the independent unsplit reference."
} catch {
    $report.status = 'error'; $report.error = $_.Exception.Message; throw
} finally {
    foreach ($role in $nodes.Keys) {
        $node = $nodes[$role]
        if (-not $node.proc.HasExited) { $node.proc.Kill(); $node.proc.WaitForExit() }
        if ($node.rest) { $node.lines.Add($node.rest.GetAwaiter().GetResult()) }
        [IO.File]::WriteAllLines((Join-Path $dir "$role.stdout.log"), $node.lines.ToArray())
        [IO.File]::WriteAllText((Join-Path $dir "$role.stderr.log"), $node.errors.GetAwaiter().GetResult())
        $node.proc.Dispose()
    }
    $report | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $dir 'relay.json') -Encoding UTF8
    Write-Host "Report: $dir\relay.json"
}
if ($PassThru) { [pscustomobject]@{ mode = $Mode; file = (Join-Path $dir 'relay.json'); timing = $report.timing } }
