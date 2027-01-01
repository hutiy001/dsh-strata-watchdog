<#
.SYNOPSIS
    备份 STRATA 守夜人部署态（config / runtime / logs / 历史归档 / 缓存 / _STATE / 计划任务 / 版本信息 / 旧部署残迹）并回读校验。

.DESCRIPTION
    实现《DSH STRATA Watchdog V2.1 最终架构基线》§19「V1 迁移、升级和回滚」与 §17.2：
    - 记录 V1 SHA、分支、工作区状态和原安装路径（version/ 段 + manifest.json）；
    - 备份 config、runtime、logs、归档、缓存、计划任务定义和用户数据，并验证备份可读；
    - 全程只读源文件：不删除、不移动、不改写任何源文件内容。

    备份目录分层（每段内保留「相对基目录」的路径，便于回滚原位还原）：
        <BackupRoot>\<Label>\config\       ← <SkillDir>\config.json 及 config.json.bak-*
        <BackupRoot>\<Label>\runtime\      ← <SkillDir>\runtime\*（心跳、请求账本；不含 runtime\context）
        <BackupRoot>\<Label>\logs\         ← <SkillDir>\logs\*（服务日志、服务器日志；不含归档/缓存文件）
        <BackupRoot>\<Label>\archive\      ← 历史归档（logs\compact_archive.jsonl、logs\summary_cache.jsonl）
        <BackupRoot>\<Label>\cache\        ← 缓存（logs\blocks_cache.json）
        <BackupRoot>\<Label>\state\        ← <SkillDir>\_STATE\*（用户数据：契约/摘要/元信息）
        <BackupRoot>\<Label>\scripts\      ← <SkillDir>\scripts\*（部署位现行 Python 代码，回滚时还原为 V1 版本）
        <BackupRoot>\<Label>\guardrails\   ← <SkillDir>\..\_local_guardrails\*.py（共享护栏，同级布局契约）
        <BackupRoot>\<Label>\v2data\       ← <SkillDir>\runtime\context\{wal,archive,manifests,blocks,cache,recall}
                                                 （V2.1 专属：备份留存，但回滚**不还原**到 V1 位——V1 无法读取，见 COMPATIBILITY-NOTICE）
        <BackupRoot>\<Label>\task\         ← Export-ScheduledTask 导出的计划任务定义 XML
        <BackupRoot>\<Label>\version\      ← 版本信息（git 分支/SHA、工作区状态、V1 基线哈希、工具版本）
        <BackupRoot>\<Label>\residue\      ← 旧部署残迹（.dsh 带毒位），仅当 -IncludeOldResidue 为 true 且该目录存在

    校验：
        复制时比对「源文件 SHA256 == 备份文件 SHA256」；随后写 SHA256SUMS.txt（sha256sum 风格），
        再逐个回读备份文件重算哈希与 SHA256SUMS.txt 比对。任一不一致 ⇒ 标 FAIL 且退出码非 0。

.PARAMETER SkillDir
    现行部署技能目录。默认 C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot。
.PARAMETER BackupRoot
    备份根目录。默认 <SkillDir>\..\_v2_backup（与技能目录同级的共享区）。
.PARAMETER Label
    本次备份标签（子目录名）。默认本地时间戳 yyyyMMdd-HHmmss。仅允许字母数字 . _ -。
.PARAMETER IncludeOldResidue
    是否一并备份旧部署残迹目录。默认 'true'。
    **注意**：本参数刻意声明为 [string] 而不是 [bool]——Windows PowerShell 5.1 的
    `powershell -File` 调用无法把命令行参数绑定到 [bool] 形参（会报
    "Cannot convert value System.String to type System.Boolean"）。
    接受 'true' / 'false' / '1' / '0'（大小写不敏感）。
.PARAMETER OldResidueDir
    旧部署残迹目录（带毒位）。默认 C:\Users\Administrator\.dsh\skills\strata-local-autopilot。
.PARAMETER TaskName
    计划任务名。默认 StrataLocalWatchdog。
.PARAMETER RepoRoot
    git 仓库根（用于记录分支/SHA/工作区状态）。默认留空自动探测；探测不到则记为未知。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\watchdog\scripts\backup.ps1
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\watchdog\scripts\backup.ps1 `
      -SkillDir "$env:TEMP\wd-upgrade-test\strata-local-autopilot" -Label sandbox-01
#>
[CmdletBinding()]
param(
    [string]$SkillDir = 'C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot',
    [string]$BackupRoot = '',
    [string]$Label = '',
    [string]$IncludeOldResidue = 'true',
    [string]$OldResidueDir = 'C:\Users\Administrator\.dsh\skills\strata-local-autopilot',
    [string]$TaskName = 'StrataLocalWatchdog',
    [string]$RepoRoot = ''
)

$ErrorActionPreference = 'Stop'

# [bool] 形参无法通过 `powershell -File` 绑定（PS 5.1 限制），统一用字符串开关 + 解析
function ConvertTo-Bool([string]$v, [bool]$default) {
    if ([string]::IsNullOrWhiteSpace($v)) { return $default }
    switch ($v.Trim().ToLowerInvariant()) {
        'true'  { return $true }
        'false' { return $false }
        '1'     { return $true }
        '0'     { return $false }
        'yes'   { return $true }
        'no'    { return $false }
        'on'    { return $true }
        'off'   { return $false }
        default { throw "无法解析为布尔值（接受 true/false/1/0/yes/no/on/off）：'$v'" }
    }
}
$IncludeOldResidue = ConvertTo-Bool $IncludeOldResidue $true
# 注意：$IncludeOldResidue 是 [string] 形参，直接赋值会被强制转回字符串
# （"False" 在 PowerShell 中为真值），因此解析结果必须放进独立的布尔变量。
$IncludeOldResidueBool = [bool](ConvertTo-Bool $IncludeOldResidue $true)

function Write-Info([string]$m) { Write-Host "[信息] $m" }
function Write-Ok([string]$m)    { Write-Host "[通过] $m" }
function Write-Warn([string]$m)   { Write-Host "[警告] $m" }
function Write-Fail([string]$m)   { Write-Host "[失败] $m" }

# ── 参数规整 ────────────────────────────────────────────────────────────────
if (-not (Test-Path -LiteralPath $SkillDir -PathType Container)) {
    Write-Fail "技能目录不存在：$SkillDir"
    exit 2
}
$SkillDir   = (Resolve-Path -LiteralPath $SkillDir).ProviderPath
$SkillParent = Split-Path -Parent $SkillDir
$GuardrailsDir = Join-Path $SkillParent '_local_guardrails'

if ([string]::IsNullOrWhiteSpace($BackupRoot)) { $BackupRoot = Join-Path $SkillParent '_v2_backup' }
if ([string]::IsNullOrWhiteSpace($Label)) { $Label = (Get-Date).ToString('yyyyMMdd-HHmmss') }
if ($Label -notmatch '^[A-Za-z0-9._-]+$') {
    Write-Fail "标签含非法字符（仅允许字母数字 . _ -）：$Label"
    exit 2
}

$BackupDir = Join-Path $BackupRoot $Label
if (Test-Path -LiteralPath $BackupDir) {
    Write-Fail "备份目录已存在，拒绝覆盖：$BackupDir"
    exit 2
}
foreach ($sub in @('config','runtime','logs','archive','cache','state','scripts','guardrails','task','version','v2data','residue')) {
    [System.IO.Directory]::CreateDirectory((Join-Path $BackupDir $sub)) | Out-Null
}

$StampUtc = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
$script:Entries = @()
$script:Failures = @()

# git 调用包装：PS 5.1 下 native stderr 在 $ErrorActionPreference='Stop' 时会变成终止性错误，
# 而"当前目录不是 git 仓库"是正常情况，必须降级为可容忍。
function Invoke-GitSafe {
    param([Parameter(Mandatory=$true)][string[]]$GitArgs)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $out = & git @GitArgs 2>&1
        $rc = $LASTEXITCODE
    } catch {
        $out = @()
        $rc = -1
    } finally {
        $ErrorActionPreference = $prev
    }
    $clean = @()
    foreach ($o in @($out)) {
        $s = [string]$o
        if ($s -match '^(fatal|warning|error):') { continue }
        $clean += $s
    }
    return [pscustomobject]@{ Output = $clean; ExitCode = $rc }
}

function Add-BackupFile {
    param(
        [Parameter(Mandatory=$true)][string]$Section,
        [Parameter(Mandatory=$true)][string]$Base,
        [Parameter(Mandatory=$true)][string]$SourceFile,
        [Parameter(Mandatory=$true)][string]$RelName
    )
    $dest = Join-Path (Join-Path $BackupDir $Section) $RelName
    $parent = Split-Path -Parent $dest
    if (-not (Test-Path -LiteralPath $parent)) { [System.IO.Directory]::CreateDirectory($parent) | Out-Null }
    Copy-Item -LiteralPath $SourceFile -Destination $dest -Force
    $srcHash = (Get-FileHash -LiteralPath $SourceFile -Algorithm SHA256).Hash
    $dstHash = (Get-FileHash -LiteralPath $dest -Algorithm SHA256).Hash
    if ($srcHash -ne $dstHash) { throw "复制后哈希不一致（源=$srcHash 备份=$dstHash）：$SourceFile" }
    $len = [int64](Get-Item -LiteralPath $dest).Length
    $script:Entries += [pscustomobject]@{
        Section = $Section
        Rel     = ($RelName -replace '\\','/')
        Source  = $SourceFile
        Bytes   = $len
        Sha256  = $dstHash
    }
    return $null
}

function Add-BackupTree {
    param(
        [Parameter(Mandatory=$true)][string]$Section,
        [Parameter(Mandatory=$true)][string]$Base,
        [Parameter(Mandatory=$true)][string]$Dir
    )
    if (-not (Test-Path -LiteralPath $Dir -PathType Container)) { return 0 }
    $baseLen = $Base.TrimEnd('\').Length + 1
    $n = 0
    $items = @(Get-ChildItem -LiteralPath $Dir -Recurse -File -Force -ErrorAction SilentlyContinue)
    foreach ($it in $items) {
        $rel = $it.FullName.Substring($baseLen)
        Add-BackupFile -Section $Section -Base $Base -SourceFile $it.FullName -RelName $rel | Out-Null
        $n++
    }
    return $n
}

Write-Info "技能目录：$SkillDir"
Write-Info "备份根目录：$BackupRoot"
Write-Info "备份目录：$BackupDir"

$sectionMeta = [ordered]@{}

# ── config 段 ───────────────────────────────────────────────────────────────
$cfgBase = $SkillDir
$cfgFiles = @(Get-ChildItem -LiteralPath $SkillDir -File -Force -ErrorAction SilentlyContinue |
              Where-Object { $_.Name -eq 'config.json' -or $_.Name -like 'config.json.bak-*' })
foreach ($f in $cfgFiles) {
    Add-BackupFile -Section 'config' -Base $cfgBase -SourceFile $f.FullName -RelName $f.Name | Out-Null
}
$sectionMeta['config'] = @{ base = $cfgBase; count = $cfgFiles.Count }
Write-Info "config 段：$($cfgFiles.Count) 个文件"

# ── runtime / logs / archive / cache / state 段 ────────────────────────────
$runtimeDir = Join-Path $SkillDir 'runtime'
$logsDir    = Join-Path $SkillDir 'logs'
$ctxDir     = Join-Path $runtimeDir 'context'

$runtimeFiles = @(Get-ChildItem -LiteralPath $runtimeDir -Recurse -File -Force -ErrorAction SilentlyContinue |
                  Where-Object { $_.FullName -notlike ($ctxDir + '\*') })
foreach ($f in $runtimeFiles) {
    Add-BackupFile -Section 'runtime' -Base $runtimeDir -SourceFile $f.FullName -RelName $f.FullName.Substring($runtimeDir.TrimEnd('\').Length + 1) | Out-Null
}
$sectionMeta['runtime'] = @{ base = $runtimeDir; count = $runtimeFiles.Count }
Write-Info "runtime 段：$($runtimeFiles.Count) 个文件"

$logFiles = @(Get-ChildItem -LiteralPath $logsDir -Recurse -File -Force -ErrorAction SilentlyContinue |
              Where-Object { $_.Name -notin @('compact_archive.jsonl','summary_cache.jsonl','blocks_cache.json') })
foreach ($f in $logFiles) {
    Add-BackupFile -Section 'logs' -Base $logsDir -SourceFile $f.FullName -RelName $f.FullName.Substring($logsDir.TrimEnd('\').Length + 1) | Out-Null
}
$sectionMeta['logs'] = @{ base = $logsDir; count = $logFiles.Count }
Write-Info "logs 段：$($logFiles.Count) 个文件"

# 历史归档（V1 时代可读）：logs\compact_archive.jsonl / logs\summary_cache.jsonl
$archiveFiles = @()
foreach ($n in @('compact_archive.jsonl','summary_cache.jsonl')) {
    $p = Join-Path $logsDir $n
    if (Test-Path -LiteralPath $p -PathType Leaf) { $archiveFiles += (Get-Item -LiteralPath $p) }
}
foreach ($f in $archiveFiles) {
    Add-BackupFile -Section 'archive' -Base $SkillDir -SourceFile $f.FullName -RelName $f.FullName.Substring($SkillDir.TrimEnd('\').Length + 1) | Out-Null
}
$sectionMeta['archive'] = @{ base = $SkillDir; count = $archiveFiles.Count }
Write-Info "archive 段：$($archiveFiles.Count) 个文件（V1 可读的历史归档）"

# 缓存（V1 可读）：logs\blocks_cache.json
$cacheFiles = @()
$bc = Join-Path $logsDir 'blocks_cache.json'
if (Test-Path -LiteralPath $bc -PathType Leaf) { $cacheFiles += (Get-Item -LiteralPath $bc) }
foreach ($f in $cacheFiles) {
    Add-BackupFile -Section 'cache' -Base $SkillDir -SourceFile $f.FullName -RelName $f.FullName.Substring($SkillDir.TrimEnd('\').Length + 1) | Out-Null
}
$sectionMeta['cache'] = @{ base = $SkillDir; count = $cacheFiles.Count }
Write-Info "cache 段：$($cacheFiles.Count) 个文件（V1 可读缓存）"

# ── scripts 段：部署位当前运行的 Python 代码（回滚必须能还原 V1 版本的脚本）──
$deployScriptsDir = Join-Path $SkillDir 'scripts'
$deployScriptFiles = @(Get-ChildItem -LiteralPath $deployScriptsDir -Recurse -File -Force -ErrorAction SilentlyContinue)
foreach ($f in $deployScriptFiles) {
    Add-BackupFile -Section 'scripts' -Base $deployScriptsDir -SourceFile $f.FullName -RelName $f.FullName.Substring($deployScriptsDir.TrimEnd('\').Length + 1) | Out-Null
}
$sectionMeta['scripts'] = @{ base = $deployScriptsDir; count = $deployScriptFiles.Count }
Write-Info "scripts 段：$($deployScriptFiles.Count) 个文件（部署位现行代码，回滚时还原为 V1 版本）"

# v2data 段：V2 上下文引擎数据（wal/archive/manifests/blocks/cache/recall）
# —— 备份但不还原到 V1 位；回滚时隔离保存（§19：回滚不得删除 V2 历史归档或事务证据）
$v2Dirs = @('wal','archive','manifests','blocks','cache','recall')
$v2Files = @()
foreach ($sub in $v2Dirs) {
    $d = Join-Path $ctxDir $sub
    if (Test-Path -LiteralPath $d -PathType Container) {
        $v2Files += @(Get-ChildItem -LiteralPath $d -Recurse -File -Force -ErrorAction SilentlyContinue)
    }
}
foreach ($f in $v2Files) {
    Add-BackupFile -Section 'v2data' -Base $ctxDir -SourceFile $f.FullName -RelName $f.FullName.Substring($ctxDir.TrimEnd('\').Length + 1) | Out-Null
}
$sectionMeta['v2data'] = @{ base = $ctxDir; count = $v2Files.Count }
Write-Info "v2data 段：$($v2Files.Count) 个文件（V2 专属，备份留存但回滚不还原到 V1 位）"

$stateDir = Join-Path $SkillDir '_STATE'
$stateFiles = @(Get-ChildItem -LiteralPath $stateDir -Recurse -File -Force -ErrorAction SilentlyContinue)
foreach ($f in $stateFiles) {
    Add-BackupFile -Section 'state' -Base $stateDir -SourceFile $f.FullName -RelName $f.FullName.Substring($stateDir.TrimEnd('\').Length + 1) | Out-Null
}
$sectionMeta['state'] = @{ base = $stateDir; count = $stateFiles.Count }
Write-Info "state 段：$($stateFiles.Count) 个文件"

# ── guardrails 段（与技能目录同级，V1 硬布局契约）─────────────────────────
$guardFiles = @(Get-ChildItem -LiteralPath $GuardrailsDir -File -Force -ErrorAction SilentlyContinue | Where-Object { $_.Extension -eq '.py' })
foreach ($f in $guardFiles) {
    Add-BackupFile -Section 'guardrails' -Base $GuardrailsDir -SourceFile $f.FullName -RelName $f.Name | Out-Null
}
$sectionMeta['guardrails'] = @{ base = $GuardrailsDir; count = $guardFiles.Count }
Write-Info "guardrails 段：$($guardFiles.Count) 个文件（$GuardrailsDir）"

# ── task 段：计划任务定义 XML ───────────────────────────────────────────────
$taskFile = Join-Path $BackupDir ("task\$TaskName.xml")
$taskExported = $false
$taskNote = ''
try {
    $null = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    $xml = Export-ScheduledTask -TaskName $TaskName
    [System.IO.File]::WriteAllText($taskFile, $xml, (New-Object System.Text.UTF8Encoding($false)))
    $taskExported = $true
    $script:Entries += [pscustomobject]@{
        Section='task'; Rel="$TaskName.xml"; Source="(Export-ScheduledTask $TaskName)"
        Bytes=[int64](Get-Item -LiteralPath $taskFile).Length
        Sha256=(Get-FileHash -LiteralPath $taskFile -Algorithm SHA256).Hash
    }
    Write-Info "task 段：已导出 $TaskName 定义 XML"
} catch {
    $taskNote = "未找到计划任务 '$TaskName'（$($_.Exception.Message)）。按规范记录说明，不作为错误退出。"
    [System.IO.File]::WriteAllText((Join-Path $BackupDir 'task\NOT_FOUND.txt'), $taskNote, (New-Object System.Text.UTF8Encoding($false)))
    Write-Warn $taskNote
}
$sectionMeta['task'] = @{ base = ''; count = $(if ($taskExported) { 1 } else { 0 }) }

# ── residue 段：旧部署残迹（带毒位）────────────────────────────────────────
$residueIncluded = $false
$residueCount = 0
if ($IncludeOldResidueBool -and -not [string]::IsNullOrWhiteSpace($OldResidueDir) -and (Test-Path -LiteralPath $OldResidueDir -PathType Container)) {
    $residueIncluded = $true
    $residueCount = Add-BackupTree -Section 'residue' -Base $OldResidueDir -Dir $OldResidueDir
    $sectionMeta['residue'] = @{ base = $OldResidueDir; count = $residueCount }
    Write-Info "residue 段：$residueCount 个文件（$OldResidueDir）"
} else {
    Write-Info "residue 段：跳过（IncludeOldResidue=$IncludeOldResidueBool，目录存在=$([bool](Test-Path -LiteralPath $OldResidueDir -PathType Container))）"
}

# ── version 段：V1 SHA / 分支 / 工作区状态 / 原安装路径 ────────────────────
$gitInfo = @{ available = $false; repo = ''; branch = ''; commit = ''; dirty = $null; dirtyDetail = @() }
if ([string]::IsNullOrWhiteSpace($RepoRoot) -and (Test-Path -LiteralPath $SkillDir -PathType Container)) {
    $probe = Invoke-GitSafe @('-C', $SkillDir, 'rev-parse', '--show-toplevel')
    if ($probe.ExitCode -eq 0 -and $probe.Output.Count -gt 0) { $RepoRoot = ($probe.Output | Select-Object -First 1) }
}
if (-not [string]::IsNullOrWhiteSpace($RepoRoot)) {
    $gitInfo.available = $true
    $gitInfo.repo = $RepoRoot
    $b = Invoke-GitSafe @('-C', $RepoRoot, 'rev-parse', '--abbrev-ref', 'HEAD')
    if ($b.Output.Count -gt 0) { $gitInfo.branch = ($b.Output | Select-Object -First 1) }
    $c = Invoke-GitSafe @('-C', $RepoRoot, 'rev-parse', 'HEAD')
    if ($c.Output.Count -gt 0) { $gitInfo.commit = ($c.Output | Select-Object -First 1) }
    $st = Invoke-GitSafe @('-C', $RepoRoot, 'status', '--porcelain=v1', '--untracked-files=all')
    if ($st.ExitCode -eq 0) {
        $gitInfo.dirty = ($st.Output.Count -gt 0)
        $gitInfo.dirtyDetail = @($st.Output | Select-Object -First 50)
    }
}

$deployedSvc = Join-Path $SkillDir 'scripts\watchdog_service.py'
$v1Baseline = @{ skill_dir = $SkillDir; deployed_watchdog_service = $null; deployed_config = $null }
if (Test-Path -LiteralPath $deployedSvc -PathType Leaf) {
    $v1Baseline.deployed_watchdog_service = @{
        path = $deployedSvc
        bytes = [int64](Get-Item -LiteralPath $deployedSvc).Length
        sha256 = (Get-FileHash -LiteralPath $deployedSvc -Algorithm SHA256).Hash
    }
}
$deployedCfg = Join-Path $SkillDir 'config.json'
if (Test-Path -LiteralPath $deployedCfg -PathType Leaf) {
    $v1Baseline.deployed_config = @{
        path = $deployedCfg
        bytes = [int64](Get-Item -LiteralPath $deployedCfg).Length
        sha256 = (Get-FileHash -LiteralPath $deployedCfg -Algorithm SHA256).Hash
    }
}

$pyExe = ''
try {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $v = & python -V 2>&1
    $ErrorActionPreference = $prev
    $pyExe = ($v | Select-Object -First 1)
    if (-not $pyExe) { $pyExe = '未知' }
} catch { $pyExe = '未知' }

$versionDoc = [ordered]@{
    schema          = 'strata-watchdog-backup-version/1'
    created_utc     = $StampUtc
    tool            = 'backup.ps1'
    original_install_path = $SkillDir
    python          = $pyExe
    git             = $gitInfo
    v1_baseline     = $v1Baseline
    task_name       = $TaskName
    task_exported   = $taskExported
    task_note       = $taskNote
}
$versionPath = Join-Path $BackupDir 'version\deployment-info.json'
[System.IO.File]::WriteAllText($versionPath, ($versionDoc | ConvertTo-Json -Depth 8), (New-Object System.Text.UTF8Encoding($false)))
$sectionMeta['version'] = @{ base = ''; count = 1 }
$script:Entries += [pscustomobject]@{
    Section='version'; Rel='deployment-info.json'; Source=$versionPath
    Bytes=[int64](Get-Item -LiteralPath $versionPath).Length
    Sha256=(Get-FileHash -LiteralPath $versionPath -Algorithm SHA256).Hash
}

# ── SHA256SUMS.txt（sha256sum 风格：<HASH>  <相对路径>）────────────────────
$sumsPath = Join-Path $BackupDir 'SHA256SUMS.txt'
$sb = New-Object System.Text.StringBuilder
foreach ($e in $script:Entries) {
    [void]$sb.AppendLine(("{0}  {1}/{2}" -f $e.Sha256, $e.Section, $e.Rel))
}[System.IO.File]::WriteAllText($sumsPath, $sb.ToString(), (New-Object System.Text.UTF8Encoding($false)))

# ── 回读校验：逐个重算哈希与 SHA256SUMS.txt 比对 ──────────────────────────
$verified = 0
$failed = 0
foreach ($e in $script:Entries) {
    $p = Join-Path $BackupDir ("{0}\{1}" -f $e.Section, ($e.Rel -replace '/','\'))
    if (-not (Test-Path -LiteralPath $p -PathType Leaf)) {
        $script:Failures += "缺失：$($e.Section)/$($e.Rel)"
        $failed++
        continue
    }
    try {
        $h = (Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash
        $fs = [System.IO.File]::Open($p, 'Open', 'Read', 'ReadWrite')
        $null = $fs.ReadByte()
        $fs.Close()
    } catch {
        $script:Failures += "不可读：$($e.Section)/$($e.Rel) —— $($_.Exception.Message)"
        $failed++
        continue
    }
    if ($h -ne $e.Sha256) {
        $script:Failures += "哈希不一致：$($e.Section)/$($e.Rel)（记录=$($e.Sha256) 回读=$h）"
        $failed++
    } else {
        $verified++
    }
}

# ── manifest.json ──────────────────────────────────────────────────────────
$totalBytes = 0
foreach ($e in $script:Entries) { $totalBytes += $e.Bytes }
$manifest = [ordered]@{
    schema       = 'strata-watchdog-backup/1'
    label        = $Label
    created_utc  = $StampUtc
    machine      = $env:COMPUTERNAME
    user         = $env:USERNAME
    skill_dir    = $SkillDir
    backup_root  = $BackupRoot
    backup_dir   = $BackupDir
    guardrails_dir = $GuardrailsDir
    file_count   = $script:Entries.Count
    total_bytes  = [int64]$totalBytes
    verified     = $verified
    failed       = $failed
    git          = $gitInfo
    task         = @{ name = $TaskName; exported = $taskExported; note = $taskNote }
    residue      = @{ included = $residueIncluded; dir = $(if ($residueIncluded) { $OldResidueDir } else { '' }); count = $residueCount }
    sections     = $sectionMeta
    files        = @($script:Entries | ForEach-Object {
                       [ordered]@{ section=$_.Section; path=$_.Rel; source=$_.Source; bytes=$_.Bytes; sha256=$_.Sha256 }
                   })
}
$manifestPath = Join-Path $BackupDir 'manifest.json'
[System.IO.File]::WriteAllText($manifestPath, ($manifest | ConvertTo-Json -Depth 8), (New-Object System.Text.UTF8Encoding($false)))

Write-Info "文件总数：$($script:Entries.Count)，总字节：$totalBytes"
Write-Info "SHA256SUMS.txt：$sumsPath"
Write-Info "manifest.json：$manifestPath"

if ($failed -gt 0) {
    Write-Fail "备份回读校验失败 $failed 项："
    foreach ($f in $script:Failures) { Write-Fail "  - $f" }
    exit 1
}
Write-Ok "备份完成且回读校验通过（$verified/$($script:Entries.Count)）"
exit 0
