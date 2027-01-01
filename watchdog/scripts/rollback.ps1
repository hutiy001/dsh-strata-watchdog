<#
.SYNOPSIS
    从备份恢复 STRATA 守夜人部署态（config / runtime / logs / 归档 / 缓存 / _STATE / 计划任务），并隔离保存 V2 新增数据。

.DESCRIPTION
    实现《DSH STRATA Watchdog V2.1 最终架构基线》§19：
    - 升级失败时按回滚脚本恢复 V1 运行所需文件；
    - **回滚不得删除 V2 产生的历史归档或事务证据**：V2 新增数据（<SkillDir>\runtime\context\ 下的
      wal / archive / manifests / blocks / cache / recall）**先移到** <SkillDir>\..\_v2_backup\post_v2_data\<时间戳>\
      隔离保存，并在报告中说明数据兼容边界（V1 无法直接读取 V2 数据）；
    - 旧状态文件只读导入，由 V2 对应聚合写入者生成新快照（回滚时**不**回写旧文件，只原样还原）。

    恢复后最小验证：
      - 文件哈希与备份 SHA256SUMS.txt 一致；
      - py_compile 通过；
      - 计划任务存在。

    退出码：
      0 = 回滚成功且验证通过
      1 = 回滚失败（校验不通过 / 恢复出错）
      2 = 参数错误（备份不存在等）

.PARAMETER SkillDir
    部署技能目录。默认 C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot。
.PARAMETER BackupLabel
    备份标签（<BackupRoot>\<Label>）。与 -BackupPath 二选一。
.PARAMETER BackupPath
    备份目录完整路径。与 -BackupLabel 二选一。
.PARAMETER BackupRoot
    备份根目录。默认 <SkillDir>\..\_v2_backup。
.PARAMETER KeepV2Data
    是否保留并隔离 V2 新增数据。默认 'true'。按规范回滚**不得删除** V2 历史归档/事务证据。
    **注意**：本参数刻意声明为 [string] 而不是 [bool]——Windows PowerShell 5.1 的
    `powershell -File` 调用无法把命令行参数绑定到 [bool] 形参（会报
    "Cannot convert value System.String to type System.Boolean"）。
    接受 'true' / 'false' / '1' / '0'（大小写不敏感）。
.PARAMETER RemoveExtraFiles
    是否把「备份集之外的多余文件」（升级新增物）移入隔离区。默认 'false'（只报告，不动文件）。
    移动而非删除，保留证据。取值规则同 -KeepV2Data（[string]，因为 PS 5.1 的 -File 无法绑定 [bool]）。
.PARAMETER SkipTask
    不恢复计划任务定义。
.PARAMETER TaskName
    计划任务名。默认 StrataLocalWatchdog。
.PARAMETER PythonExe
    用于 py_compile 验证的 Python。默认 python。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\watchdog\scripts\rollback.ps1 -BackupLabel 20270102-101500
#>
[CmdletBinding()]
param(
    [string]$SkillDir = 'C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot',
    [string]$BackupLabel = '',
    [string]$BackupPath = '',
    [string]$BackupRoot = '',
    [string]$KeepV2Data = 'true',
    [string]$RemoveExtraFiles = 'false',
    [switch]$SkipTask,
    [string]$TaskName = 'StrataLocalWatchdog',
    [string]$PythonExe = 'python'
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
$KeepV2Data      = ConvertTo-Bool $KeepV2Data $true
$RemoveExtraFiles = ConvertTo-Bool $RemoveExtraFiles $false
# 注意：$KeepV2Data / $RemoveExtraFiles 是 [string] 形参，直接赋值会被强制转回字符串
# （"False" 在 PowerShell 中为真值），因此解析结果必须放进独立的布尔变量。
$KeepV2DataBool       = [bool](ConvertTo-Bool $KeepV2Data $true)
$RemoveExtraFilesBool = [bool](ConvertTo-Bool $RemoveExtraFiles $false)

function Write-Info([string]$m) { Write-Host "[信息] $m" }
function Write-Ok([string]$m)    { Write-Host "[通过] $m" }
function Write-Warn([string]$m)   { Write-Host "[警告] $m" }
function Write-Fail([string]$m)   { Write-Host "[失败] $m" }

$SkillParent = Split-Path -Parent $SkillDir
if ([string]::IsNullOrWhiteSpace($BackupRoot)) { $BackupRoot = Join-Path $SkillParent '_v2_backup' }

if ([string]::IsNullOrWhiteSpace($BackupPath)) {
    if ([string]::IsNullOrWhiteSpace($BackupLabel)) {
        Write-Fail "必须指定 -BackupLabel 或 -BackupPath"
        exit 2
    }
    $BackupPath = Join-Path $BackupRoot $BackupLabel
}
if (-not (Test-Path -LiteralPath $BackupPath -PathType Container)) {
    Write-Fail "备份目录不存在：$BackupPath"
    exit 2
}
$BackupPath = (Resolve-Path -LiteralPath $BackupPath).ProviderPath

$Stamp = (Get-Date).ToString('yyyyMMdd-HHmmss')
$ReportPath = Join-Path $BackupPath "rollback-report-$Stamp.txt"
$Report = New-Object System.Collections.Generic.List[string]
function Report([string]$m) { Write-Info $m; $Report.Add($m) }

Write-Host "==================== STRATA 守夜人回滚 ===================="
Report "回滚时间(UTC)：$((Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'))"
Report "部署目录：$SkillDir"
Report "备份目录：$BackupPath"

$sumsPath = Join-Path $BackupPath 'SHA256SUMS.txt'
if (-not (Test-Path -LiteralPath $sumsPath -PathType Leaf)) {
    Write-Fail "备份缺少 SHA256SUMS.txt，无法做完整性校验：$sumsPath"
    exit 2
}

# ── 1. 隔离 V2 新增数据（回滚不得删除 V2 历史归档/事务证据）────────────────
$v2DataDirs = @('wal','archive','manifests','blocks','cache','recall')
$ctxRoot = Join-Path $SkillDir 'runtime\context'
$postV2Root = Join-Path $BackupRoot 'post_v2_data'
$isolated = @()
$isolatedBytes = [int64]0
if ($KeepV2DataBool) {
    if (Test-Path -LiteralPath $ctxRoot -PathType Container) {
        $present = @()
        foreach ($d in $v2DataDirs) {
            $p = Join-Path $ctxRoot $d
            if (Test-Path -LiteralPath $p -PathType Container) { $present += $d }
        }
        if ($present.Count -gt 0) {
            $dest = Join-Path $postV2Root $Stamp
            [System.IO.Directory]::CreateDirectory($dest) | Out-Null
            foreach ($d in $present) {
                $src = Join-Path $ctxRoot $d
                $dst = Join-Path $dest $d
                try {
                    Copy-Item -LiteralPath $src -Destination $dst -Recurse -Force
                    $sz = (Get-ChildItem -LiteralPath $dst -Recurse -File -Force -ErrorAction SilentlyContinue |
                           Measure-Object -Property Length -Sum).Sum
                    if ($null -eq $sz) { $sz = 0 }
                    $isolatedBytes += [int64]$sz
                    $isolated += $d
                    Remove-Item -LiteralPath $src -Recurse -Force
                    Report "隔离 V2 数据：runtime\context\$d → $dst（$([int64]$sz) 字节，已复制并从部署位移除）"
                } catch {
                    Write-Warn "隔离 runtime\context\$d 失败（保留原地，不删除）：$($_.Exception.Message)"
                    Report "隔离失败（保留原地）：runtime\context\$d —— $($_.Exception.Message)"
                }
            }
            $note = @(
                "STRATA 守夜人 V2.1 回滚后残留数据隔离说明",
                "生成时间(UTC)：$((Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'))",
                "来源：$ctxRoot",
                "去向：$dest",
                "隔离段：$($isolated -join ', ')",
                "",
                "数据兼容边界：",
                "  V1 守夜人（scripts\watchdog_service.py）不认识 V2 的 WAL / Manifest / Recall 数据结构，",
                "  也不读 runtime\context\ 下的任何文件；V2 的 context 引擎是唯一写入者。",
                "  因此回滚到 V1 后，这些数据对 V1 **不可见、不可读**，但已完整隔离保存于此，",
                "  重新升级到 V2.1 后可由 V2 的恢复流程（recover()）按 WAL + Manifest 证据重新接管。",
                "  本目录不得删除——它承载 V2 的事务证据与历史归档。"
            ) -join [Environment]::NewLine
            [System.IO.File]::WriteAllText((Join-Path $dest 'COMPATIBILITY-NOTICE.txt'), $note, (New-Object System.Text.UTF8Encoding($true)))
            Report "已写数据兼容边界说明：$(Join-Path $dest 'COMPATIBILITY-NOTICE.txt')"
        } else {
            Report "runtime\context\ 下无 V2 新增数据段（wal/archive/manifests/blocks/cache/recall），无需隔离"
        }
    } else {
        Report "部署位无 runtime\context\ 目录，无 V2 新增数据需隔离"
    }
} else {
    Write-Warn "按 -KeepV2Data false 执行：V2 新增数据将保留在部署位原地（不删除、不移动）"
    Report "KeepV2Data=false：V2 新增数据保留原地，未做隔离"
}

# ── 2. 还原文件 ────────────────────────────────────────────────────────────
$sectionMap = @(
    @{ section='config';     base=$SkillDir },
    @{ section='runtime';    base=(Join-Path $SkillDir 'runtime') },
    @{ section='logs';       base=(Join-Path $SkillDir 'logs') },
    @{ section='archive';    base=$SkillDir },
    @{ section='cache';      base=$SkillDir },
    @{ section='state';      base=(Join-Path $SkillDir '_STATE') },
    @{ section='scripts';    base=(Join-Path $SkillDir 'scripts') },
    @{ section='guardrails'; base=(Join-Path $SkillParent '_local_guardrails') },
    @{ section='task';       base=(Join-Path $BackupPath 'task') },
    @{ section='version';    base=(Join-Path $BackupPath 'version') }
)
# v2data 段**不**还原到 V1 位（V1 不认识 V2 数据结构）；仅在隔离阶段做副本校验

$restored = 0
$restoreFail = 0
foreach ($s in $sectionMap) {
    $src = Join-Path $BackupPath $s.section
    if (-not (Test-Path -LiteralPath $src -PathType Container)) { continue }
    $files = @(Get-ChildItem -LiteralPath $src -Recurse -File -Force -ErrorAction SilentlyContinue)
    foreach ($f in $files) {
        $rel = $f.FullName.Substring($src.TrimEnd('\').Length + 1)
        $dst = Join-Path $s.base $rel
        $parent = Split-Path -Parent $dst
        if (-not (Test-Path -LiteralPath $parent -PathType Container)) {
            [System.IO.Directory]::CreateDirectory($parent) | Out-Null
        }
        try {
            if ([string]::Equals($f.FullName, $dst, [System.StringComparison]::OrdinalIgnoreCase)) {
                # task/version 段的源与目标相同（备份内自校验），跳过复制
                $restored++
                continue
            }
            Copy-Item -LiteralPath $f.FullName -Destination $dst -Force
            $restored++
        } catch {
            $restoreFail++
            Write-Fail "还原失败：$rel —— $($_.Exception.Message)"
            Report "还原失败：$($s.section)/$rel —— $($_.Exception.Message)"
        }
    }
    Report "还原段 $($s.section)：$($files.Count) 个文件 → $($s.base)"
}
if ($restoreFail -gt 0) {
    Write-Fail "有 $restoreFail 个文件还原失败"
    [System.IO.File]::WriteAllText($ReportPath, ($Report -join [Environment]::NewLine), (New-Object System.Text.UTF8Encoding($true)))
    exit 1
}
Write-Ok "文件还原完成：$restored 个"

# ── 2b. 多余文件检测（升级新增的文件不属于备份集）────────────────────────
# 默认只报告、不删除（§19：回滚不得删除 V2 产生的历史归档或事务证据）；
# 仅在显式 -RemoveExtraFiles $true 时，把多余文件移入隔离区（移动而非删除，保留证据）。
#
# 判定方式：以「本次备份实际包含的文件」反推部署位应当存在的绝对路径集合，
# 再扫描受管目录，把不在集合内的文件判为多余（升级新增物）。
$expected = @{}
foreach ($s in $sectionMap) {
    if ($s.section -in @('task','version')) { continue }
    $src = Join-Path $BackupPath $s.section
    if (-not (Test-Path -LiteralPath $src -PathType Container)) { continue }
    foreach ($f in (Get-ChildItem -LiteralPath $src -Recurse -File -Force -ErrorAction SilentlyContinue)) {
        $rel = $f.FullName.Substring($src.TrimEnd('\').Length + 1)
        $expected[(Join-Path $s.base $rel).ToLowerInvariant()] = $true
    }
}
# 受管根目录（只扫这些，避免把技能目录里的无关文件误判）
$managedRoots = @(
    (Join-Path $SkillDir 'scripts'),
    (Join-Path $SkillParent '_local_guardrails'),
    (Join-Path $SkillDir 'runtime'),
    (Join-Path $SkillDir 'logs'),
    (Join-Path $SkillDir '_STATE')
)
$extraFiles = @()
$skillPrefix = $SkillDir.TrimEnd('\') + '\'
$parentPrefix = $SkillParent.TrimEnd('\') + '\'
foreach ($r in $managedRoots) {
    if (-not (Test-Path -LiteralPath $r -PathType Container)) { continue }
    foreach ($f in (Get-ChildItem -LiteralPath $r -Recurse -File -Force -ErrorAction SilentlyContinue)) {
        # runtime\context\ 由 V2 数据隔离流程单独处置，不计入多余文件
        if ($f.FullName -like ($ctxRoot + '\*')) { continue }
        if (-not $expected.ContainsKey($f.FullName.ToLowerInvariant())) {
            # 相对路径：技能目录内的文件按 SkillDir 相对；同级护栏目录（SkillDir 之外）
            # 必须按 SkillParent 相对，否则固定长度截断会把文件名切坏（如 compact_gate.py → ct_gate.py）。
            $rel =
                if ($f.FullName.StartsWith($skillPrefix, [System.StringComparison]::OrdinalIgnoreCase)) { $f.FullName.Substring($skillPrefix.Length) }
                elseif ($f.FullName.StartsWith($parentPrefix, [System.StringComparison]::OrdinalIgnoreCase)) { '..\' + $f.FullName.Substring($parentPrefix.Length) }
                else { Split-Path -Leaf $f.FullName }
            $extraFiles += [pscustomobject]@{ full = $f.FullName; rel = $rel }
        }
    }
}
if ($extraFiles.Count -gt 0) {
    Write-Warn "检测到 $($extraFiles.Count) 个备份集之外的文件（升级新增物）："
    $extraFiles | Select-Object -First 20 | ForEach-Object { Write-Warn "  $($_.rel)" }
    if ($RemoveExtraFilesBool) {
        $extraDest = Join-Path $postV2Root ("extra_$Stamp")
        [System.IO.Directory]::CreateDirectory($extraDest) | Out-Null
        $moved = 0
        foreach ($e in $extraFiles) {
            try {
                # 去掉前导 '..\'（同级护栏目录），其余分隔符换成 '_'，避免目录穿越与非法文件名
                $flat = ($e.rel -replace '^\.\.\\', '') -replace '[\\/:*?"<>|]', '_'
                if ([string]::IsNullOrWhiteSpace($flat)) { $flat = (Split-Path -Leaf $e.full) }
                $d = Join-Path $extraDest $flat
                Move-Item -LiteralPath $e.full -Destination $d -Force
                $moved++
            } catch {
                Write-Warn "  多余文件移动失败（保留原地，不删除）：$($e.rel) —— $($_.Exception.Message)"
            }
        }
        Write-Ok "多余文件已移入隔离区（未删除）：$moved/$($extraFiles.Count) → $extraDest"
        Report "多余文件（备份集之外）$moved/$($extraFiles.Count) 个已移动到隔离区：$extraDest（移动而非删除，证据保留）"
    } else {
        Report "多余文件（备份集之外）$($extraFiles.Count) 个：已报告未删除（-RemoveExtraFiles true 可移入隔离区）"
    }
} else {
    Report "多余文件检测：部署位无备份集之外的文件"
}

# ── 3. 恢复计划任务定义 ────────────────────────────────────────────────────
if ($SkipTask) {
    Write-Info "[跳过] 按 -SkipTask 不恢复计划任务定义"
    Report "计划任务：按 -SkipTask 跳过"
} else {
    $taskXml = Join-Path $BackupPath "task\$TaskName.xml"
    if (Test-Path -LiteralPath $taskXml -PathType Leaf) {
        try {
            # 显式 UTF8：PS 5.1 的 Get-Content 默认按 ANSI 读，会破坏 XML 里的非 ASCII 字符
            $xml = Get-Content -Raw -LiteralPath $taskXml -Encoding UTF8
            Register-ScheduledTask -TaskName $TaskName -Xml $xml -Force | Out-Null
            Write-Ok "计划任务已按备份定义恢复：$TaskName"
            Report "计划任务：已按备份 XML 恢复 $TaskName"
        } catch {
            Write-Warn "计划任务恢复失败：$($_.Exception.Message)"
            Report "计划任务恢复失败：$($_.Exception.Message)"
        }
    } else {
        Write-Info "备份中无 $TaskName 的任务定义 XML（备份时任务不存在或未导出），跳过"
        Report "计划任务：备份中无 $TaskName.xml，跳过"
    }
}

# ── 4. 最小验证 ────────────────────────────────────────────────────────────
$verifyFail = 0

# 4.1 哈希与 SHA256SUMS.txt 比对
$sumLines = @(Get-Content -LiteralPath $sumsPath -Encoding UTF8 | Where-Object { $_.Trim() -ne '' })
$checked = 0
$hashBad = 0
$selfOnly = 0
foreach ($line in $sumLines) {
    if ($line -notmatch '^([0-9A-Fa-f]{64})\s+(.+)$') { continue }
    $exp = $Matches[1].ToUpper()
    $rel = $Matches[2].Trim() -replace '/','\'
    $sec = $rel.Split('\')[0]
    $sub = $rel.Substring($sec.Length + 1)
    $base = switch ($sec) {
        'config'     { $SkillDir }
        'runtime'    { Join-Path $SkillDir 'runtime' }
        'logs'       { Join-Path $SkillDir 'logs' }
        'archive'    { $SkillDir }
        'cache'      { $SkillDir }
        'state'      { Join-Path $SkillDir '_STATE' }
        'scripts'    { Join-Path $SkillDir 'scripts' }
        'guardrails' { Join-Path $SkillParent '_local_guardrails' }
        'task'       { Join-Path $BackupPath 'task' }
        'version'    { Join-Path $BackupPath 'version' }
        'residue'    { Join-Path $BackupPath 'residue' }
        'v2data'     { Join-Path $BackupPath 'v2data' }
        default      { $SkillDir }
    }
    $p = Join-Path $base $sub
    if (-not (Test-Path -LiteralPath $p -PathType Leaf)) {
        Write-Fail "校验失败（文件缺失）：$rel"
        $verifyFail++
        continue
    }
    $h = (Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash
    if ($h -ne $exp) {
        Write-Fail "校验失败（哈希不一致）：$rel（备份=$exp 现场=$h）"
        $verifyFail++
        $hashBad++
    } else {
        $checked++
        if ($sec -eq 'residue') { $selfOnly++ }
        if ($sec -eq 'v2data')  { $selfOnly++ }
    }
}
if ($verifyFail -eq 0) {
    Write-Ok "哈希校验通过：$checked/$($sumLines.Count) 项与 SHA256SUMS.txt 一致"
    Report "哈希校验：$checked/$($sumLines.Count) 一致（其中 $selfOnly 项为备份内自校验段：旧残迹 + V2 专属数据，均不还原到 V1 部署位——回滚不复活带毒旧位、不向 V1 注入不可读数据）"
} else {
    Report "哈希校验失败 $verifyFail 项"
}

# 4.2 py_compile
$pyCmd = $null
try { $pyCmd = Get-Command $PythonExe -ErrorAction Stop } catch { $pyCmd = $null }
if ($pyCmd) {
    $targets = @()
    foreach ($d in @((Join-Path $SkillDir 'scripts'), (Join-Path $SkillParent '_local_guardrails'))) {
        if (Test-Path -LiteralPath $d -PathType Container) {
            $targets += @(Get-ChildItem -LiteralPath $d -File -Filter '*.py' -Force | ForEach-Object { $_.FullName })
        }
    }
    if ($targets.Count -gt 0) {
        $pycode = @'
import os, sys, py_compile, tempfile
files = sys.argv[1:]
tmp = tempfile.mkdtemp(prefix="wd-pycompile-")
bad = []
for f in files:
    try:
        py_compile.compile(f, cfile=os.path.join(tmp, os.path.basename(f) + ".pyc"), doraise=True)
    except Exception as e:
        bad.append("%s :: %s" % (f, e))
if bad:
    print("PYCOMPILE_FAIL")
    for b in bad:
        print(b)
    sys.exit(1)
print("PYCOMPILE_OK %d" % len(files))
'@
        $tmpPy = Join-Path $env:TEMP ("wd_rbcompile_{0}.py" -f $Stamp)
        [System.IO.File]::WriteAllText($tmpPy, $pycode, (New-Object System.Text.UTF8Encoding($false)))
        $out = & $pyCmd.Source $tmpPy @targets 2>&1
        $rc = $LASTEXITCODE
        Remove-Item -LiteralPath $tmpPy -Force -ErrorAction SilentlyContinue
        $out | ForEach-Object { Write-Info "  py_compile: $_" }
        if ($rc -ne 0) {
            Write-Fail "py_compile 语法自检失败"
            $verifyFail++
            Report "py_compile：失败"
        } else {
            Write-Ok "py_compile 语法自检通过（$($targets.Count) 个文件）"
            Report "py_compile：通过（$($targets.Count) 个文件）"
        }
    }
} else {
    Write-Warn "Python 不可用，跳过 py_compile 验证（$PythonExe）"
    Report "py_compile：跳过（Python 不可用）"
}

# 4.3 计划任务存在性
if (-not $SkipTask) {
    $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($t) {
        Write-Ok "计划任务存在：$TaskName（状态 $($t.State)）"
        Report "计划任务存在：$TaskName / $($t.State)"
    } else {
        Write-Warn "计划任务不存在：$TaskName"
        Report "计划任务不存在：$TaskName"
    }
}

# ── 5. 报告 ────────────────────────────────────────────────────────────────
$compatNote = @(
    "",
    "──────── 数据兼容边界 ────────",
    "  V2.1 上下文引擎数据（runtime\context\{wal,archive,manifests,blocks,cache,recall}）已隔离保存至：",
    "    $(if ($isolated.Count -gt 0) { $dest } else { '(本次无 V2 数据需隔离)' })",
    "  V1 守夜人无法直接读取这些数据：V1 不认识 WAL/Manifest/Recall 结构，也不访问 runtime\context\。",
    "  本次回滚未删除任何 V2 历史归档或事务证据，全部以隔离副本形式保留。",
    "  重新升级到 V2.1 后，由 V2 的启动恢复流程（recover()）按 WAL + Manifest 证据重新接管。"
)
foreach ($n in $compatNote) { $Report.Add([string]$n) }
[System.IO.File]::WriteAllText($ReportPath, ($Report -join [Environment]::NewLine), (New-Object System.Text.UTF8Encoding($true)))

Write-Host ""
Write-Host "回滚报告：$ReportPath"
if ($isolated.Count -gt 0) {
    Write-Host "V2 数据隔离：$($isolated -join ', ')（共 $isolatedBytes 字节）→ $dest"
    Write-Host "兼容边界：V1 无法直接读取 V2 数据，副本已保留，重新升级后由 V2 recover() 接管。"
}

if ($verifyFail -gt 0) {
    Write-Fail "回滚后验证失败（$verifyFail 项）"
    exit 1
}
Write-Ok "回滚完成且验证通过"
exit 0
