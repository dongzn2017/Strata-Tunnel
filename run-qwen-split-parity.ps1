param(
    [string]$PresetPath = '.\.local\iq3xxs-resident.json',
    [switch]$LongPrompt, [switch]$PassThru,
    [switch]$PrimaryBaseline, [switch]$BeyondKvWindow,
    [ValidateSet(8192,32768)][int]$PrimaryContext = 8192,
    [ValidateSet(0,20480)][int]$PrimaryKvWindow = 0
)

$ErrorActionPreference = 'Stop'
if ((Get-Location).ProviderPath -ne $PSScriptRoot) { throw "Run from $PSScriptRoot" }
if (-not $PrimaryBaseline -and ($PSBoundParameters.ContainsKey('PrimaryContext') -or $PSBoundParameters.ContainsKey('PrimaryKvWindow'))) { throw 'Context/window overrides require -PrimaryBaseline' }
if ($PrimaryBaseline -and $PrimaryKvWindow -gt $PrimaryContext) { throw 'The requested KV window exceeds context' }
if ($BeyondKvWindow -and (-not $PrimaryBaseline -or $PrimaryContext -ne 32768)) { throw 'The 24K input test requires a 32K primary baseline' }
$preset = Get-Content -LiteralPath $PresetPath -Raw | ConvertFrom-Json
$primaryEngine = '.\upstream\strata.exe'
$exe = if ($PrimaryBaseline) { (Get-Item -LiteralPath $primaryEngine).FullName } else { (Get-Item -LiteralPath $preset.exe).FullName }
$expectedVersion = if ($PrimaryBaseline) { '0.1.70' } else { '0.1.69' }
$build = Get-Content -LiteralPath (Join-Path (Split-Path $exe) 'BUILD.json') -Raw | ConvertFrom-Json
if ($build.version -ne $expectedVersion) { throw "Expected Qwen engine $expectedVersion, got $($build.version)" }

function Get-PresetValue([string]$Name) {
    $index = [array]::IndexOf($preset.args, $Name)
    if ($index -lt 0 -or $index + 1 -ge $preset.args.Count) { throw "Missing preset option: $Name" }
    return (Get-Item -LiteralPath $preset.args[$index + 1]).FullName
}

$native = Get-PresetValue '--native'
if ((Split-Path $native -Leaf) -ne 'Qwen3.8-Flash-Next-UD-IQ3_XXS-00001-of-00004.gguf') { throw "Unexpected model: $native" }
$receipt = Get-Content -LiteralPath (Join-Path (Split-Path (Split-Path $native)) 'pack-receipt.json') -Raw | ConvertFrom-Json
if ($receipt.shards.Count -ne 4) { throw 'Expected four GGUF shards' }
$engram = if ($PrimaryBaseline) { (Get-Item -LiteralPath 'E:\Models\Strata-Shared\Qwen3.8-Flash-Next\engram-IQ4_NL-v31.gguf').FullName } else { Get-PresetValue '--ple-gguf' }
foreach ($shard in $receipt.shards) {
    $weightPath = if ($PrimaryBaseline -and $shard.name -like '*-00004-of-00004.gguf') { $engram } else { Join-Path (Split-Path $native) $shard.name }
    if ((Get-Item -LiteralPath $weightPath).Length -ne $shard.size) { throw "Wrong shard length: $weightPath" }
}
$freeGiB = [math]::Round((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1MB, 1)
if ($freeGiB -lt 40) { throw "32 GiB expert budget needs at least 40 GiB free to run this test; currently $freeGiB GiB" }
$series = if ($PrimaryBaseline) { 'qwen-primary-0170' } elseif ($LongPrompt) { 'qwen-iq3-long-parity' } else { 'qwen-iq3-parity' }
if ($PrimaryBaseline) {
    $active = @(Get-Process -Name 'strata','strata-split-*','strata-inkling','strata-hy4','llama-server','ollama_llama_server' -ErrorAction SilentlyContinue)
    if ($active.Count) { throw "Existing local inference process found; not stopped or replaced: $($active.ProcessName -join ', ')" }
    $gpu = & nvidia-smi -i 0 --query-gpu=name,memory.free,utilization.gpu --format=csv,noheader,nounits | ConvertFrom-Csv -Header name,free,util
    if ($LASTEXITCODE -ne 0 -or $gpu.name -notmatch 'RTX 5070' -or [int]$gpu.free -lt 8192 -or [int]$gpu.util -gt 25) { throw 'GPU 0 is not an idle RTX 5070 with at least 8 GiB available; nothing started' }
    $engineVersion = (& $exe --version | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or $engineVersion -notmatch '\b0\.1\.70\b') { throw "Unexpected installed binary: $engineVersion" }
}
$outDir = Join-Path $PSScriptRoot ("artifacts\$series\" + [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss-fff'))
$null = New-Item -ItemType Directory -Path $outDir -Force
$promptIds = @(16,11,220,17,11,220,18,11,220,19,11,220,20,11)
if ($LongPrompt) {
    $promptIds = @(foreach ($number in 1..80) {
        if ($number -gt 1) { 220 }
        foreach ($digit in ([string]$number).ToCharArray()) { 15 + [int]::Parse([string]$digit) }
        11
    })
}
if ($BeyondKvWindow) {
    $promptIds = @(foreach ($number in 1000..5095) {
        220
        foreach ($digit in ([string]$number).ToCharArray()) { 15 + [int]::Parse([string]$digit) }
        11
    })
    if ($promptIds.Count -ne 24576) { throw 'Incorrect 24K input length' }
}
$count = 32
$request = "GEN $count temperature=0 seed=42 ckpt=0 " + ($promptIds -join ',')
$profilePath = Get-PresetValue '--expert-profile'
$context = '1024'; $kvWindow = '1024'; $reserve = '224'; $workers = '6'
if ($PrimaryBaseline) {
    $profilePath = (Copy-Item -LiteralPath $profilePath -Destination (Join-Path $outDir 'expert-profile.bin') -PassThru).FullName
    $context = [string]$PrimaryContext; $kvWindow = [string]$PrimaryKvWindow; $reserve = '1024'; $workers = '5'
}
$common = @('--serve', '--pack', (Get-PresetValue '--pack'), '--native', $native, '--ple-gguf', $engram,
    '--ple-io', 'direct', '--expert-profile', $profilePath, '--resident-experts', '--resident-budget-gib', '32',
    '--no-prefill-borrow', '--expert-cache', '1500', '--prefill', '256', '--max-context', $context, '--kv', 'k8v4', '--kv-resident', $kvWindow,
    '--vram-reserve-mib', $reserve, '--pool-workers', $workers, '--adapt-every', '0', '--adapt-swaps', '0', '--pcie-frac', '0',
    '--conversation-cache-mib', '0', '--spec', '2', '--suffix-draft', '0', '--lookup-max-t', '0', '--lookup-chain', '0', '--stats')
$splitArgs = @(); if (-not $PrimaryBaseline) { $splitArgs = @('--layer-split', '24', '--split-device', '0') }
$childEnv = [ordered]@{}
foreach ($setting in $preset.env.PSObject.Properties) { $childEnv[$setting.Name] = [string]$setting.Value }
$childEnv['STRATA_ADAPT_FETCH'] = '0'
$childEnv['STRATA_PREFILL_CPU_SHARE'] = '0'
$childEnv['CUDA_VISIBLE_DEVICES'] = '0'
$reportPath = Join-Path $outDir 'parity.json'
$report = [ordered]@{ status = 'running'; engine = $exe; version = $build.version; engine_sha256 = (Get-FileHash -LiteralPath $exe).Hash;
    preset = $PresetPath; model_revision = $receipt.revision; gpu = (@(& nvidia-smi -i 0 --query-gpu=name,driver_version,memory.free --format=csv,noheader) -join ''); free_ram_gib_at_start = $freeGiB;
    prompt_ids = $promptIds; requested_tokens = $count; request = $request; common_args = $common; environment = $childEnv; split_extra_args = $splitArgs; arms = [ordered]@{} }
if ($PrimaryBaseline) {
    $report.scope = 'Single local RTX 5070 Qwen primary; no layer split, network or expert helper'
    $report.release = 'v0.2.23'; $report.binary_version = $engineVersion; $report.source_commit = $build.commit
    $report.profile_sha256 = (Get-FileHash -LiteralPath $profilePath).Hash
}

function Save-Report { $report | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $reportPath -Encoding UTF8 }

function Invoke-Arm([string]$Name, [string[]]$ExtraArgs) {
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $exe
    $info.Arguments = (($common + $ExtraArgs | ForEach-Object { '"' + $_ + '"' }) -join ' ')
    $info.WorkingDirectory = $PSScriptRoot
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    foreach ($key in @($info.EnvironmentVariables.Keys)) {
        if ($key -like 'STRATA_*') { $info.EnvironmentVariables.Remove($key) }
    }
    foreach ($key in $childEnv.Keys) { $info.EnvironmentVariables[$key] = $childEnv[$key] }
    $info.EnvironmentVariables['PATH'] = (Split-Path $exe) + ';' + $env:PATH
    $tokens = [Collections.Generic.List[int]]::new()
    $lines = [Collections.Generic.List[string]]::new()
    $arrivals = [Collections.Generic.List[double]]::new()
    $timer = [Diagnostics.Stopwatch]::new()
    $ready = $false
    $done = $null
    $stderrPath = Join-Path $outDir "$Name.stderr.log"
    Write-Host "Starting $Name (logs: $outDir)"
    $process = [Diagnostics.Process]::Start($info)
    $errors = $process.StandardError.ReadToEndAsync()
    try {
        $deadline = [DateTime]::UtcNow.AddMinutes(12)
        while (-not $done) {
            $pending = $process.StandardOutput.ReadLineAsync()
            $remaining = [int][math]::Max(0, ($deadline - [DateTime]::UtcNow).TotalMilliseconds)
            if (-not $pending.Wait($remaining)) { throw "$Name timed out; inspect $stderrPath" }
            $line = $pending.GetAwaiter().GetResult()
            if ($null -eq $line) { throw "$Name closed stdout before DONE; inspect $stderrPath" }
            $lines.Add($line)
            if ($line -match '^ERR(?: |$)') { throw "${Name}: $line" }
            if ($line -match '^READY ') {
                if ($ready) { throw "$Name sent READY twice" }
                $ready = $true
                if ($PrimaryBaseline) {
                    $readyFree = [int](& nvidia-smi -i 0 --query-gpu=memory.free --format=csv,noheader,nounits)
                    $timer.Start()
                }
                $process.StandardInput.WriteLine($request)
                $process.StandardInput.Flush()
                $deadline = [DateTime]::UtcNow.AddMinutes($(if ($BeyondKvWindow) { 15 } else { 3 }))
            } elseif ($line -match '^T (\d+)$') {
                $tokens.Add([int]$Matches[1])
                if ($PrimaryBaseline) { $arrivals.Add($timer.Elapsed.TotalMilliseconds) }
            }
            elseif ($line -match '^DONE ') { $done = $line }
        }
        $process.StandardInput.Close()
        if (-not $process.WaitForExit(30000)) { throw "$Name did not exit after EOF" }
        if ($process.ExitCode -ne 0) { throw "$Name exited $($process.ExitCode)" }
    } finally {
        if (-not $process.HasExited) { $process.Kill(); $process.WaitForExit() }
        $stderr = $errors.GetAwaiter().GetResult()
        [IO.File]::WriteAllText($stderrPath, $stderr)
        [IO.File]::WriteAllLines((Join-Path $outDir "$Name.stdout.log"), $lines.ToArray())
        $process.Dispose()
    }
    $fields = $done -split '\s+'
    $stageLine = @($stderr -split '\r?\n' | Where-Object { $_ -match 'layer split: layers ' }) -join ' '
    if (($Name -eq 'split' -and $stageLine -notmatch '0-23 \(CUDA0\), 24-47 \(CUDA0\)') -or ($Name -ne 'split' -and $stageLine)) { throw "Unexpected $Name layer layout: $stageLine" }
    if (-not $ready -or $tokens.Count -ne $count -or $fields[1] -ne "$count" -or $fields[2] -ne [string]$promptIds.Count -or $fields[5] -ne 'length' -or $fields[6] -ne '0' -or $fields[7] -ne '0') { throw "Incomplete or drafted $Name run: $done ($($tokens.Count) token IDs)" }
    Write-Host "$Name completed: $done $stageLine"
    $result = [ordered]@{ tokens = $tokens.ToArray(); done = $done; stage_layout = $stageLine }
    if ($PrimaryBaseline) {
        $statusLines = @($lines | Where-Object { $_ -like 'INFO *' })
        if ($statusLines.Count -ne 1) { throw 'Missing or ambiguous runtime INFO record' }
        $facts = [ordered]@{}
        foreach ($field in [regex]::Matches($statusLines[0], '(?:^|\s)(\w+)=([^\s]+)')) { $facts[$field.Groups[1].Value] = $field.Groups[2].Value }
        if ($facts.engine -ne $expectedVersion -or $facts.context -ne $context -or $facts.kv -ne 'k8v4' -or $facts.kv_resident -ne $kvWindow -or $facts.prefill_stages -ne '1') { throw "Primary KV placement not verified: $($statusLines[0])" }
        $streamed = [regex]::Match($stderr, 'KV streaming: (\d+) of (\d+) cells per QSA layer in VRAM, the K/V in ([\d.]+) GiB of pinned RAM')
        if ($PrimaryKvWindow -eq 0 -and $streamed.Success) { throw 'Unexpected host KV streaming on the full-VRAM arm' }
        if ($PrimaryKvWindow -gt 0 -and (-not $streamed.Success -or $streamed.Groups[1].Value -ne $kvWindow -or $streamed.Groups[2].Value -ne $context)) { throw 'Host KV copy not confirmed by the engine log' }
        if ($stderr.IndexOf($engram, [StringComparison]::OrdinalIgnoreCase) -lt 0) { throw 'Requested E: Engram was not confirmed in the engine log' }
        $elapsed = $arrivals[$count - 1] - $arrivals[0]
        if ($arrivals.Count -ne $count -or $elapsed -le 0) { throw 'Invalid decode arrival times' }
        $result.effective = $facts; $result.ready_free_vram_mib = $readyFree; $result.kv_stream_log = $streamed.Value
        $result.prompt_ms = [double]::Parse($fields[3], [Globalization.CultureInfo]::InvariantCulture)
        $result.ttft_ms = $arrivals[0]; $result.decode_tps = 1000 * ($count - 1) / $elapsed; $result.output_arrival_ms = $arrivals.ToArray()
        $result.request_expert_file_blobs = [long]$fields[12]
        $result.request_expert_file_mb = [double]::Parse($fields[13], [Globalization.CultureInfo]::InvariantCulture)
    }
    return $result
}

Save-Report
try {
    $report.arms.unsplit = Invoke-Arm 'unsplit' @()
    if ($PrimaryBaseline) { $report.status = 'ok' }
    else {
        Save-Report
        $report.arms.split = Invoke-Arm 'split' $splitArgs
        $report.first_mismatch = $null
        for ($index = 0; $index -lt $count; $index++) {
            if ($report.arms.unsplit.tokens[$index] -ne $report.arms.split.tokens[$index]) {
                $report.first_mismatch = @{ position = $index + 1; unsplit = $report.arms.unsplit.tokens[$index]; split = $report.arms.split.tokens[$index] }
                break
            }
        }
        $report.status = if ($null -eq $report.first_mismatch) { 'match' } else { 'mismatch' }
    }
} catch {
    $report.status = 'error'
    $report.error = $_.Exception.Message
    throw
} finally { Save-Report; Write-Host "Report: $reportPath" }
if ($report.status -eq 'mismatch') { throw "First token mismatch at position $($report.first_mismatch.position)" }
if ($PrimaryBaseline) {
    $primary = $report.arms.unsplit
    Write-Host ('PASS Qwen {0} on 5070: context={1} kv_resident={2} TTFT={3:N1} ms decode={4:N2} tok/s ready_free={5} MiB' -f $build.version,$context,$kvWindow,$primary.ttft_ms,$primary.decode_tps,$primary.ready_free_vram_mib)
} else { Write-Host "PASS: all $count greedy token IDs matched; both arms used GPU 0 without drafting." }
if ($PassThru) { $reportPath }