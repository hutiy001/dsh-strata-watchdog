<#
.SYNOPSIS
    STRATA 守夜人 V1 → V2.1 升级脚本（备份 → 隔离旧残迹 → 部署（含 V2 包树）→ 配置迁移 → 计划任务 → 哈希对账验证 → 包树自检 → 失败自动回滚）。

.DESCRIPTION
    实现《DSH STRATA Watchdog V2.1 最终架构基线》§19「V1 迁移、升级和回滚」与 §17.2「执行 V1 升级，失败时验证回滚」。

    固定执行顺序：
      1. 前置检查：git 工作区干净、源文件齐全、Python 可用、py_compile 全量语法自检
      2. 自动备份（先备份再动任何东西；-BackupLabel 可复用指定备份）
      3. 隔离旧部署残迹（.dsh 带毒位）：先复制进备份目录，再重命名为 disabled- 前缀，写 residue-isolated.txt
      4. 部署新文件：scripts/*.py → <SkillDir>\scripts\；_local_guardrails/*.py → <SkillDir>\..\_local_guardrails\（同级硬布局契约）；V2 python 包树 → <SkillDir>\watchdog\（ADR-013 决策 1）
      5. 配置迁移：已有 config.json 不覆盖（保留用户调参），只做读时兼容检查并报告；否则由 config.example.json 生成并替换 {{...}} 占位符
      6. 计划任务：注册/更新 StrataLocalWatchdog（登录触发 + pythonw + 既有设置）
      7. 验证：调用 verify-deploy-parity.ps1；不一致 ⇒ 升级失败 ⇒ 自动调用 rollback.ps1 回滚到升级前备份
      7b. 包树自检：V2 包树 py_compile + import watchdog.app.bootstrap 可导入性自检；失败 ⇒ 同上自动回滚
      8. 全程写 upgrade-<timestamp>.log（每步 PASS/FAIL/SKIP + 实际执行的动作）

    退出码：
      0 = 升级成功（对账全部一致）
      1 = 升级失败（已自动回滚，或回滚也失败）
      2 = 参数/前置检查失败（未做任何改动）
      3 = 干跑发现问题（-DryRun，仅报告）

.PARAMETER SkillDir
    部署技能目录。默认 C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot。
.PARAMETER SourceRoot
    仓库侧 watchdog 源根（含 scripts\ 与 _local_guardrails\）。默认取本脚本上级目录。
.PARAMETER BackupLabel
    复用哪次备份（跳过自动备份，直接用该备份做回滚基线）。留空 = 自动新建备份。
.PARAMETER SkipTask
    跳过计划任务注册/更新。
.PARAMETER DryRun
    只做检查与计划输出，不修改任何文件（不备份、不部署、不注册任务、不隔离残迹）。
.PARAMETER OldResidueDir
    旧部署残迹目录（带毒位）。默认 C:\Users\Administrator\.dsh\skills\strata-local-autopilot。
.PARAMETER SkipResidue
    完全跳过旧残迹检测与隔离。
.PARAMETER TaskName
    计划任务名。默认 StrataLocalWatchdog。
.PARAMETER PythonExe
    用于语法自检的 Python。默认 python（需能跑标准库）。
.PARAMETER AllowDirty
    允许在 git 工作区不干净时继续（默认中止）。仅用于仓库本身正在开发、且待部署文件未被改动的场景。
.PARAMETER ServerPy
    新建 config.json 时替换 {{SERVER_PY}} 的值。
.PARAMETER StrataHome
    新建 config.json 时替换 {{STRATA_HOME}} / {{STRATA_COMPONENTS_DIR}} 的值。
.PARAMETER ModelConfig
    新建 config.json 时替换 {{MODEL_CONFIG}} 的值。
.PARAMETER TokenizerDir
    新建 config.json 时替换 {{TOKENIZER_DIR}} 的值。
.PARAMETER ModelKey
    新建 config.json 时替换 {{DEFAULT_MODEL_KEY}} 的值。
.PARAMETER ModelAlias
    新建 config.json 时替换 {{DEFAULT_MODEL_ALIAS}} 的值。
.PARAMETER PeerSkillDir
    新建 config.json 时替换 {{PEER_SKILL_DIR}} 的值。留空 = 与技能目录同级的 llama-local-autopilot。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\watchdog\scripts\upgrade.ps1 -DryRun
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\watchdog\scripts\upgrade.ps1 `
      -SkillDir "$env:TEMP\wd-upgrade-test\strata-local-autopilot" -SkipTask
#>
[CmdletBinding()]
param(
    [string]$SkillDir = 'C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot',
    [string]$SourceRoot = '',
    [string]$BackupLabel = '',
    [switch]$SkipTask,
    [switch]$DryRun,
    [string]$OldResidueDir = 'C:\Users\Administrator\.dsh\skills\strata-local-autopilot',
    [switch]$SkipResidue,
    [string]$TaskName = 'StrataLocalWatchdog',
    [string]$PythonExe = 'python',
    [switch]$AllowDirty,
    [string]$ServerPy = 'F:/StrataData/components/control/0.1.75.2/serve/server.py',
    [string]$StrataHome = 'F:/StrataData',
    [string]$ModelConfig = 'F:/StrataData/home/strata-qwen4-gsq-rco-uncensored-iq3xs-cvec.json',
    [string]$TokenizerDir = 'F:/AI/models/Qwen4-35B-A3B-GSQ-RCO-Official-IQ3_XXS/pack/tokenizer',
    [string]$ModelKey = 'qwen4-gsq-rco-uncensored-iq3xs',
    [string]$ModelAlias = 'qwen4-gsq-rco-uncensored-iq3xs,Qwen4-35B-A3B-GSQ-RCO-Uncensored-IQ3_XXS,uncensored-cvec,strata-uncensored',
    [string]$PeerSkillDir = ''
)

$ErrorActionPreference = 'Stop'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if ([string]::IsNullOrWhiteSpace($SourceRoot)) { $SourceRoot = Split-Path -Parent $ScriptDir }
if ([string]::IsNullOrWhiteSpace($PeerSkillDir)) {
    $PeerSkillDir = Join-Path (Split-Path -Parent $SkillDir) 'llama-local-autopilot'
}

$Stamp      = (Get-Date).ToString('yyyyMMdd-HHmmss')
$SkillParent = Split-Path -Parent $SkillDir
$GuardrailsDeploy = Join-Path $SkillParent '_local_guardrails'
$BackupRoot = Join-Path $SkillParent '_v2_backup'
$LogPath    = Join-Path $BackupRoot "upgrade-$Stamp.log"
$LogLines   = New-Object System.Collections.Generic.List[string]
# ── ADR-013 决策 1：V2 python 包树（子包名单 / 排除名单）────────────────────
# 与 install-watchdog-bom.ps1 / stage_deploy_layout.py / verify-deploy-parity.ps1
# **逐字一致**：四处（安装 / 升级 / 搭台 / 对账）同口径，哈希对账闸才对得上。
# 护栏（_local_guardrails）必须在排除名单里：ADR-011 单一真源 —— 真源只有
# <SkillDir>\..\_local_guardrails\ 那一份，包树里绝不能出现副本。
$PackageSubpackages = @(
  'adapters', 'app', 'compatibility', 'context', 'control',
  'infrastructure', 'intelligence', 'lifecycle', 'proxy', 'resources'
)
$PackageExcludeDirs = @(
  'scripts', 'tests', 'logs', 'runtime', '_STATE', '__pycache__', '_local_guardrails'
)

function Write-Info([string]$m) { Write-Host "[信息] $m"; $script:LogLines.Add("INFO  $m") }
function Write-Ok([string]$m)    { Write-Host "[通过] $m"; $script:LogLines.Add("PASS  $m") }
function Write-Warn([string]$m)   { Write-Host "[警告] $m"; $script:LogLines.Add("WARN  $m") }
function Write-Fail([string]$m)   { Write-Host "[失败] $m"; $script:LogLines.Add("FAIL  $m") }
function Write-Skip([string]$m)   { Write-Host "[跳过] $m"; $script:LogLines.Add("SKIP  $m") }

function Save-Log {
    try {
        [System.IO.Directory]::CreateDirectory($BackupRoot) | Out-Null
        [System.IO.File]::WriteAllText($LogPath, ($script:LogLines -join [Environment]::NewLine), (New-Object System.Text.UTF8Encoding($true)))
    } catch { Write-Host "[警告] 日志写入失败：$($_.Exception.Message)" }
}

# git 调用包装：PS 5.1 下 native stderr 在 $ErrorActionPreference='Stop' 时会变成终止性错误，
# 而"不是 git 仓库"是正常情况，必须降级为可容忍。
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

# 调用子脚本（powershell -File ...）：子进程写 stderr 在 $ErrorActionPreference='Stop' 下会变成终止性错误，
# 必须降级为可容忍；退出码仍如实取回。
function Invoke-Script {
    param([Parameter(Mandatory=$true)][string[]]$ScriptArgs)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $out = & powershell @ScriptArgs 2>&1
        $rc = $LASTEXITCODE
    } catch {
        $out = @($_.Exception.Message)
        $rc = -1
    } finally {
        $ErrorActionPreference = $prev
    }
    $lines = @()
    foreach ($o in @($out)) { $lines += [string]$o }
    return [pscustomobject]@{ Output = $lines; ExitCode = $rc }
}

# 调用 Python（native stderr 在 $ErrorActionPreference='Stop' 下会变成终止性错误，
# 必须降级为可容忍；退出码仍如实取回）。
function Invoke-PythonSafe {
    param([Parameter(Mandatory=$true)][string[]]$PyArgs)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $out = & $script:pyPath @PyArgs 2>&1
        $rc = $LASTEXITCODE
    } catch {
        $out = @($_.Exception.Message)
        $rc = -1
    } finally {
        $ErrorActionPreference = $prev
    }
    $lines = @()
    foreach ($o in @($out)) { $lines += [string]$o }
    return [pscustomobject]@{ Output = $lines; ExitCode = $rc }
}
# ── 步骤 1：前置检查 ────────────────────────────────────────────────────────
Write-Host "==================== STRATA 守夜人 V2.1 升级 ===================="
Write-Info "时间戳：$Stamp"
Write-Info "部署目标：$SkillDir"
Write-Info "仓库源根：$SourceRoot"
if ($DryRun) { Write-Info "模式：DryRun（不修改任何文件）" }

$precheckFailed = $false

# 1.1 源目录存在
if (-not (Test-Path -LiteralPath $SourceRoot -PathType Container)) {
    Write-Fail "仓库源目录不存在：$SourceRoot"
    $precheckFailed = $true
}

# 1.2 源文件齐全
$requiredFiles = @(
    (Join-Path $SourceRoot 'scripts\watchdog_service.py'),
    (Join-Path $SourceRoot 'scripts\strata_lifecycle.py'),
    (Join-Path $SourceRoot 'scripts\strata_tokenizer.py'),
    (Join-Path $SourceRoot '_local_guardrails\compact_archive.py'),
    (Join-Path $SourceRoot '_local_guardrails\compact_blocks.py'),
    (Join-Path $SourceRoot '_local_guardrails\external_state.py'),
    (Join-Path $SourceRoot '_local_guardrails\guardrails.py'),
    (Join-Path $SourceRoot 'config.example.json'),
    (Join-Path $SourceRoot 'install-watchdog.ps1'),
    (Join-Path $SourceRoot 'README.md')
)
# ADR-013 决策 1：V2 包树必需项并入「源文件齐全」清单 ——
# 10 个子包的 __init__.py 与入口 app\bootstrap.py 缺任意一个，部署位上的包树
# 就是残的（import watchdog.app.bootstrap 直接 ImportError）。
# 子包**目录**是容器，不能混进 $requiredFiles（那里按 -PathType Leaf 判文件），
# 单独在 1.2b 查。
foreach ($pkg in $PackageSubpackages) {
    $requiredFiles += (Join-Path $SourceRoot "$pkg\__init__.py")
}
$requiredFiles += (Join-Path $SourceRoot 'app\bootstrap.py')
$missing = @()
foreach ($f in $requiredFiles) {
    if (-not (Test-Path -LiteralPath $f -PathType Leaf)) { $missing += $f }
}
if ($missing.Count -gt 0) {
    Write-Fail "源目录缺少关键文件（$($missing.Count) 个）："
    foreach ($m in $missing) { Write-Fail "  - $m" }
    $precheckFailed = $true
} else {
    Write-Ok "源文件齐全（$($requiredFiles.Count) 项）"
}

# 1.2b ADR-013 决策 1：V2 包树源结构齐全（包根 + 10 个子包目录）
# 为什么要在**前置检查**里卡死：源侧包树不全时，步骤 4 只会「少复制」甚至
# 「不复制」包树（只 WARN），要一直等到步骤 7b 在部署位上自检才炸 —— 那时
# 备份已建、部署已改，回滚代价大得多。这里先拦 ⇒ 退出码 2，未做任何改动。
# 包根 = 源根目录本身（部署位对应 <SkillDir>\watchdog\）。
$packageDirMissing = @()
foreach ($pkg in $PackageSubpackages) {
    $pkgDir = Join-Path $SourceRoot $pkg
    if (-not (Test-Path -LiteralPath $pkgDir -PathType Container)) { $packageDirMissing += $pkg }
}
if ($packageDirMissing.Count -gt 0) {
    Write-Fail "V2 包树缺少子包目录（$($packageDirMissing.Count) 个）：$($packageDirMissing -join ', ')"
    $precheckFailed = $true
} else {
    Write-Ok "V2 包树源结构齐全（包根 1 + 子包 $($PackageSubpackages.Count)）"
}

# 1.3 Python 可用
$pyCmd = $null
try { $pyCmd = Get-Command $PythonExe -ErrorAction Stop } catch { $pyCmd = $null }
if (-not $pyCmd) {
    Write-Fail "Python 不可用：$PythonExe"
    $precheckFailed = $true
} else {
    $pyPath = $pyCmd.Source
    $pyVer = ''
    try {
        $prev = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        $pyVer = (& $pyPath -V 2>&1 | Select-Object -First 1)
        $ErrorActionPreference = $prev
    } catch { $pyVer = '版本未知' }
    Write-Ok "Python 可用：$pyPath（$pyVer）"
}

# 1.4 py_compile 全量语法自检（cfile 指向临时目录，避免污染仓库 __pycache__）
if ($pyCmd) {
    $compileTargets = @()
    foreach ($d in @((Join-Path $SourceRoot 'scripts'), (Join-Path $SourceRoot '_local_guardrails'))) {
        if (Test-Path -LiteralPath $d -PathType Container) {
            $compileTargets += @(Get-ChildItem -LiteralPath $d -File -Filter '*.py' -Force | ForEach-Object { $_.FullName })
        }
    }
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
    $tmpPy = Join-Path $env:TEMP ("wd_compile_{0}.py" -f $Stamp)
    [System.IO.File]::WriteAllText($tmpPy, $pycode, (New-Object System.Text.UTF8Encoding($false)))
    $compileOut = & $pyPath $tmpPy @compileTargets 2>&1
    $compileRc = $LASTEXITCODE
    Remove-Item -LiteralPath $tmpPy -Force -ErrorAction SilentlyContinue
    $compileOut | ForEach-Object { Write-Info "  py_compile: $_" }
    if ($compileRc -ne 0) {
        Write-Fail "py_compile 语法自检失败（$($compileTargets.Count) 个文件）"
        $precheckFailed = $true
    } else {
        Write-Ok "py_compile 语法自检通过（$($compileTargets.Count) 个文件）"
    }
}

# 1.5 git 工作区状态（记录 V1 SHA / 分支 / 工作区状态）
$gitRoot = ''
try {
    $p = Invoke-GitSafe @('-C', $SourceRoot, 'rev-parse', '--show-toplevel')
    if ($p.ExitCode -eq 0 -and $p.Output.Count -gt 0) { $gitRoot = ($p.Output | Select-Object -First 1) }
} catch { $gitRoot = '' }
$gitBranch = ''; $gitCommit = ''; $gitDirty = $false; $gitStatus = @()
if ($gitRoot) {
    $b = Invoke-GitSafe @('-C', $gitRoot, 'rev-parse', '--abbrev-ref', 'HEAD')
    if ($b.Output.Count -gt 0) { $gitBranch = ($b.Output | Select-Object -First 1) }
    $c = Invoke-GitSafe @('-C', $gitRoot, 'rev-parse', 'HEAD')
    if ($c.Output.Count -gt 0) { $gitCommit = ($c.Output | Select-Object -First 1) }
    $st = Invoke-GitSafe @('-C', $gitRoot, 'status', '--porcelain=v1', '--untracked-files=all')
    if ($st.ExitCode -eq 0) { $gitStatus = @($st.Output); $gitDirty = ($gitStatus.Count -gt 0) }
    Write-Info "git 仓库：$gitRoot  分支：$gitBranch  HEAD：$gitCommit"
    # 载荷范围：只有「实际会被部署到运行位的源文件」脏才算危险；
    # 仓库其它文件（含本运维脚本自身 *.ps1、文档）脏只记录不阻断。
    $payloadDirty = @()
    foreach ($s in $gitStatus) {
        if ($s.Length -lt 4) { continue }
        $rel = $s.Substring(3).Trim().Trim('"') -replace '\\','/'
        $rel = $rel -replace '^\.\./',''
        $isPayload =
            ($rel -like 'watchdog/scripts/*.py') -or
            ($rel -like 'watchdog/_local_guardrails/*.py') -or
            ($rel -eq 'watchdog/config.example.json')
        # ADR-013：V2 包树也是部署载荷（子包里的改动同样会被复制到部署位）
        if (-not $isPayload) {
            foreach ($sub in $PackageSubpackages) {
                if ($rel -like ("watchdog/{0}/*" -f $sub)) { $isPayload = $true; break }
            }
        }
        if ($isPayload) { $payloadDirty += $s }
    }
    if ($payloadDirty.Count -gt 0) {
        if ($AllowDirty) {
            Write-Warn "待部署的源文件在 git 工作区被改动（$($payloadDirty.Count) 项），但已指定 -AllowDirty，继续部署。前 20 项："
            foreach ($s in ($payloadDirty | Select-Object -First 20)) { Write-Warn "  $s" }
        } else {
            Write-Fail "待部署的源文件在 git 工作区被改动（$($payloadDirty.Count) 项），中止以免覆盖未提交改动。"
            foreach ($s in ($payloadDirty | Select-Object -First 20)) { Write-Fail "  $s" }
            Write-Fail "（如确知这些改动就是要部署的内容，加 -AllowDirty 继续。）"
            $precheckFailed = $true
        }
    } elseif ($gitDirty) {
        if ($AllowDirty) {
            Write-Warn "git 工作区不干净（$($gitStatus.Count) 项，非部署载荷），但已指定 -AllowDirty，继续。前 20 项："
            $gitStatus | Select-Object -First 20 | ForEach-Object { Write-Warn "  $_" }
        } else {
            Write-Warn "git 工作区不干净（$($gitStatus.Count) 项，均非部署载荷：scripts\*.py / _local_guardrails\*.py / config.example.json），记录但不阻断。"
            $gitStatus | Select-Object -First 10 | ForEach-Object { Write-Warn "  $_" }
        }
    } else {
        Write-Ok "git 工作区干净（分支 $gitBranch / $gitCommit）"
    }
} else {
    Write-Warn "未找到 git 仓库（源根 $SourceRoot），跳过工作区状态检查"
}

# 1.6 部署目录布局检查（§17.2：路径空格/非 ASCII/端口/权限）
$skillPathChecks = @()
if (Test-Path -LiteralPath $SkillDir -PathType Container) {
    $skillPathChecks += "部署目录已存在：$SkillDir"
} else {
    $skillPathChecks += "部署目录不存在（将新建）：$SkillDir"
}
if ($SkillDir -match ' ') { $skillPathChecks += "注意：部署路径含空格" } else { $skillPathChecks += "部署路径无空格" }
$nonAscii = [regex]::Matches($SkillDir, '[^\x00-\x7F]')
if ($nonAscii.Count -gt 0) { $skillPathChecks += "注意：部署路径含非 ASCII 字符 $($nonAscii.Count) 处" } else { $skillPathChecks += "部署路径全 ASCII" }
$skillPathChecks | ForEach-Object { Write-Info "  路径检查：$_" }

if ($precheckFailed) {
    Write-Fail "前置检查未通过，升级中止（未修改任何文件）"
    Save-Log
    exit 2
}

# ── 步骤 2：备份 ────────────────────────────────────────────────────────────
$backupScript = Join-Path $ScriptDir 'backup.ps1'
$effectiveBackupDir = ''
if ([string]::IsNullOrWhiteSpace($BackupLabel)) {
    if ($DryRun) {
        Write-Skip "DryRun：跳过自动备份（真实执行时会先生成 $BackupRoot\<时间戳>）"
    } else {
        Write-Info "步骤 2：自动备份"
        $bkArgs = @('-NoProfile','-ExecutionPolicy','Bypass','-File', $backupScript,
                    '-SkillDir', $SkillDir, '-BackupRoot', $BackupRoot, '-Label', $Stamp,
                    '-TaskName', $TaskName)
        if (-not [string]::IsNullOrWhiteSpace($OldResidueDir)) { $bkArgs += @('-OldResidueDir', $OldResidueDir) }
        $bkRes = Invoke-Script $bkArgs
        $bkRes.Output | ForEach-Object { Write-Host $_ }
        if ($bkRes.ExitCode -ne 0) {
            Write-Fail "自动备份失败（退出码 $($bkRes.ExitCode)），升级中止"
            Save-Log
            exit 2
        }
        $effectiveBackupDir = Join-Path $BackupRoot $Stamp
        Write-Ok "自动备份完成：$effectiveBackupDir"
    }
} else {
    $effectiveBackupDir = Join-Path $BackupRoot $BackupLabel
    if (-not (Test-Path -LiteralPath $effectiveBackupDir -PathType Container)) {
        Write-Fail "指定的备份标签不存在：$effectiveBackupDir"
        Save-Log
        exit 2
    }
    Write-Info "步骤 2：复用既有备份 $effectiveBackupDir（跳过新建备份）"
}

# ── 步骤 3：隔离旧部署残迹 ──────────────────────────────────────────────────
$residueActions = New-Object System.Collections.Generic.List[string]
if ($SkipResidue) {
    Write-Skip "步骤 3：按 -SkipResidue 跳过旧残迹隔离"
} elseif ($DryRun) {
    if (Test-Path -LiteralPath $OldResidueDir -PathType Container) {
        Write-Skip "DryRun：检测到旧残迹目录 $OldResidueDir（真实执行时将重命名 config.json / runtime / logs / scripts 为 disabled- 前缀）"
    } else {
        Write-Info "步骤 3：未检测到旧残迹目录 $OldResidueDir"
    }
} else {
    Write-Info "步骤 3：隔离旧部署残迹 $OldResidueDir"
    if (Test-Path -LiteralPath $OldResidueDir -PathType Container) {
        $targets = @('config.json','runtime','logs','scripts')
        foreach ($t in $targets) {
            $src = Join-Path $OldResidueDir $t
            if (-not (Test-Path -LiteralPath $src)) {
                $residueActions.Add("SKIP  $t 不存在")
                continue
            }
            if ((Split-Path -Leaf $src) -like 'disabled-*') {
                $residueActions.Add("SKIP  $t 已是 disabled- 前缀，不重复处理")
                continue
            }
            $dst = Join-Path $OldResidueDir ("disabled-" + $t)
            # 先复制进备份目录（残迹段），再改名；原文件不丢
            if ($effectiveBackupDir) {
                $bkDir = Join-Path $effectiveBackupDir 'residue'
                [System.IO.Directory]::CreateDirectory($bkDir) | Out-Null
                $bk = Join-Path $bkDir $t
                if ((Get-Item -LiteralPath $src).PSIsContainer) {
                    Copy-Item -LiteralPath $src -Destination $bk -Recurse -Force
                } else {
                    Copy-Item -LiteralPath $src -Destination $bk -Force
                }
                $residueActions.Add("COPY  $t → 备份 residue/$t")
            }
            Rename-Item -LiteralPath $src -NewName ("disabled-" + $t) -Force
            $residueActions.Add("RENAME $t → disabled-$t")
        }
        $residueReport = Join-Path $OldResidueDir 'residue-isolated.txt'
        $residueActions.Add("TIME  $((Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'))")
        $residueActions.Add("WHY   旧部署残迹带毒（V1 qwen4-q6k 配置 + 旧 watchdog_service.py），经 ADR-011 §5 决策 5 隔离，防止被旧任务复活")
        [System.IO.File]::WriteAllText($residueReport, ($residueActions -join [Environment]::NewLine), (New-Object System.Text.UTF8Encoding($true)))
        if ($effectiveBackupDir) {
            [System.IO.File]::WriteAllText((Join-Path $effectiveBackupDir 'residue-isolated.txt'), ($residueActions -join [Environment]::NewLine), (New-Object System.Text.UTF8Encoding($true)))
        }
        $residueActions | ForEach-Object { Write-Info "  残迹：$_" }
        Write-Ok "旧残迹隔离完成，记录于 $residueReport"
    } else {
        Write-Info "步骤 3：未检测到旧残迹目录 $OldResidueDir（无需隔离）"
    }
}

# ── 步骤 4：部署新文件 ──────────────────────────────────────────────────────
if ($DryRun) {
    Write-Skip "DryRun：跳过文件部署（scripts/*.py → <SkillDir>\scripts\，_local_guardrails/*.py → <SkillDir>\..\_local_guardrails\，V2 包树 → <SkillDir>\watchdog\）"
} else {
    Write-Info "步骤 4：部署新文件"
    foreach ($d in @('scripts','runtime','logs','_STATE')) {
        $p = Join-Path $SkillDir $d
        if (-not (Test-Path -LiteralPath $p -PathType Container)) {
            [System.IO.Directory]::CreateDirectory($p) | Out-Null
            Write-Info "  新建目录：$p"
        }
    }
    if (-not (Test-Path -LiteralPath $GuardrailsDeploy -PathType Container)) {
        [System.IO.Directory]::CreateDirectory($GuardrailsDeploy) | Out-Null
        Write-Info "  新建同级护栏目录：$GuardrailsDeploy"
    }

    $deployed = @()
    $repoScripts = @(Get-ChildItem -LiteralPath (Join-Path $SourceRoot 'scripts') -File -Filter '*.py' -Force | Sort-Object Name)
    foreach ($f in $repoScripts) {
        $dst = Join-Path (Join-Path $SkillDir 'scripts') $f.Name
        Copy-Item -LiteralPath $f.FullName -Destination $dst -Force
        $deployed += "scripts/$($f.Name) [$((Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash.Substring(0,16))]"
    }
    Write-Info "  部署 scripts：$($repoScripts.Count) 个文件"

    $repoGuard = @(Get-ChildItem -LiteralPath (Join-Path $SourceRoot '_local_guardrails') -File -Filter '*.py' -Force | Sort-Object Name)
    foreach ($f in $repoGuard) {
        $dst = Join-Path $GuardrailsDeploy $f.Name
        Copy-Item -LiteralPath $f.FullName -Destination $dst -Force
        $deployed += "_local_guardrails/$($f.Name) [$((Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash.Substring(0,16))]"
    }
    Write-Info "  部署 _local_guardrails：$($repoGuard.Count) 个文件 → $GuardrailsDeploy（同级硬布局契约）"
    # ── ADR-013 决策 1：V2 python 包树 → <SkillDir>\watchdog\ ───────────────
    # V2 的新代码用**绝对包名**互相 import（from watchdog.context.engine import ...），
    # 所以部署位上必须有一棵可导入的 `watchdog` 包：包根是 <SkillDir>，
    # <SkillDir>\watchdog\ 没有 __init__.py（命名空间包），各子包各有自己的 __init__.py。
    # 护栏**不进包树**（ADR-011 单一真源：真源只有 <SkillDir>\..\_local_guardrails\ 那一份）。
    # 子包名单 / 排除名单与 install-watchdog-bom.ps1 逐字一致（同口径 → 对账闸对得上）。
    $packageDst = Join-Path $SkillDir 'watchdog'
    $packageFiles = 0
    $packagePy = 0
    $packageMissing = @()
    foreach ($pkg in $PackageSubpackages) {
      $pkgSrc = Join-Path $SourceRoot $pkg
      if (-not (Test-Path -LiteralPath $pkgSrc -PathType Container)) {
        $packageMissing += $pkg
        continue
      }
      # 相对路径相对**包根**算：control\admin_api.py 不能被压成 admin_api.py（扁平化）
      $pkgSrcFull = (Resolve-Path -LiteralPath $pkgSrc).ProviderPath
      foreach ($f in @(Get-ChildItem -LiteralPath $pkgSrcFull -Recurse -File -Force)) {
        $inner = $f.FullName.Substring($pkgSrcFull.Length).TrimStart([char]'\', [char]'/')
        $rel = $pkg + '\' + $inner
        $parts = @($rel -split '[\\/]')
        # 末段是文件名，不参与目录排除判定
        $dirParts = @()
        if ($parts.Count -gt 1) { $dirParts = @($parts[0..($parts.Count - 2)]) }
        $excluded = $false
        foreach ($d in $dirParts) {
          if ($PackageExcludeDirs -contains $d) { $excluded = $true; break }
        }
        if ($excluded) { continue }
        $dst = Join-Path $packageDst $rel
        $dstDir = Split-Path -Parent $dst
        if (-not (Test-Path -LiteralPath $dstDir -PathType Container)) {
          [System.IO.Directory]::CreateDirectory($dstDir) | Out-Null
        }
        Copy-Item -LiteralPath $f.FullName -Destination $dst -Force
        $packageFiles = $packageFiles + 1
        if ($f.Extension -eq '.py') { $packagePy = $packagePy + 1 }
        $deployed += "watchdog/$($rel -replace '\\','/') [$((Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash.Substring(0,16))]"
      }
    }
    Write-Info "  部署 V2 包树：$packageFiles 个文件（其中 $packagePy 个 .py）→ $packageDst"
    if ($packageMissing.Count -gt 0) {
      Write-Warn "  仓库里缺少 V2 子包（并行开发中，未落地）：$($packageMissing -join ', ')"
    }
    $deployed | ForEach-Object { Write-Info "  已部署 $_" }
    Write-Ok "步骤 4：新文件部署完成"
}

# ── 步骤 5：配置迁移 ────────────────────────────────────────────────────────
$configPath = Join-Path $SkillDir 'config.json'
$examplePath = Join-Path $SourceRoot 'config.example.json'
$templateText = ''
if (Test-Path -LiteralPath $examplePath -PathType Leaf) { $templateText = Get-Content -Raw -LiteralPath $examplePath -Encoding UTF8 }

function Get-KeySet([object]$obj) {
    $set = New-Object System.Collections.Generic.HashSet[string]
    if ($null -eq $obj) { return $set }
    foreach ($p in $obj.PSObject.Properties) { [void]$set.Add($p.Name) }
    return $set
}

$templateTop = @()
if ($templateText) {
    try {
        $tplObj = $templateText | ConvertFrom-Json
        $templateTop = @((Get-KeySet $tplObj))
        $templateNested = @{}
        foreach ($p in $tplObj.PSObject.Properties) {
            if ($p.Value -is [pscustomobject]) { $templateNested[$p.Name] = @((Get-KeySet $p.Value)) }
        }
    } catch { Write-Warn "config.example.json 解析失败（模板比对降级为顶层键）：$($_.Exception.Message)" }
}

if (Test-Path -LiteralPath $configPath -PathType Leaf) {
    # 已有配置：绝不覆盖（保留用户调参）
    $cfgText = Get-Content -Raw -LiteralPath $configPath -Encoding UTF8
    $cfgObj = $null
    try {
        $cfgObj = $cfgText | ConvertFrom-Json
    } catch {
        Write-Fail "现有 config.json 无法解析为 JSON：$($_.Exception.Message)"
        Save-Log
        exit 2
    }
    Write-Info "步骤 5：现有 config.json 存在，按规范不覆盖（保留用户调参）"
    Write-Info "  读时兼容检查："
    $cfgTop = @((Get-KeySet $cfgObj))
    $unknownTop = @($cfgTop | Where-Object { $templateTop.Count -gt 0 -and $templateTop -notcontains $_ })
    $missingTop = @($templateTop | Where-Object { $cfgTop -notcontains $_ })
    if ($missingTop.Count -gt 0) {
        Write-Warn "  模板有而现配置缺失的键（按现配置继续运行，不补写）：$($missingTop -join ', ')"
    } else {
        Write-Ok "  模板顶层键全部存在"
    }
    if ($unknownTop.Count -gt 0) {
        Write-Warn "  未知字段（已保留，未丢弃）：$($unknownTop -join ', ')"
    } else {
        Write-Ok "  无未知顶层字段"
    }
    $unknownNested = @()
    foreach ($p in $cfgObj.PSObject.Properties) {
        if ($p.Value -is [pscustomobject] -and $templateNested -and $templateNested.ContainsKey($p.Name)) {
            $known = $templateNested[$p.Name]
            $sub = @((Get-KeySet $p.Value))
            $u = @($sub | Where-Object { $known -notcontains $_ })
            if ($u.Count -gt 0) { $unknownNested += ("{0}.{1}" -f $p.Name, ($u -join '|')) }
        }
    }
    if ($unknownNested.Count -gt 0) {
        Write-Warn "  未知嵌套字段（已保留，未丢弃）：$($unknownNested -join '; ')"
    }
    $leftover = [regex]::Matches($cfgText, '\{\{[A-Z_]+\}\}') | ForEach-Object { $_.Value } | Select-Object -Unique
    if ($leftover) {
        Write-Warn "  现有配置仍含未替换占位符：$($leftover -join ', ')"
    } else {
        Write-Ok "  无未替换占位符"
    }
    foreach ($rk in @('models','server','proxy','lifecycle')) {
        if ($cfgTop -contains $rk) { Write-Ok "  必需段存在：$rk" } else { Write-Warn "  必需段缺失：$rk" }
    }
    Write-Ok "步骤 5：配置迁移检查完成（保留现有 config.json）"
} else {
    if ($DryRun) {
        Write-Skip "DryRun：跳过 config.json 生成（真实执行时会由 config.example.json 生成并替换占位符）"
    } else {
        Write-Info "步骤 5：生成 config.json（由 config.example.json + 占位符替换）"
        if (-not $templateText) { Write-Fail "缺少 config.example.json，无法生成配置"; Save-Log; exit 2 }
        $skillSlash    = $SkillDir -replace '\\','/'
        $peerSlash     = $PeerSkillDir -replace '\\','/'
        $serverSlash   = $ServerPy -replace '\\','/'
        $serverCwd     = (Split-Path -Parent (Split-Path -Parent $ServerPy)) -replace '\\','/'
        $homeSlash     = $StrataHome -replace '\\','/'
        $configSlash   = $ModelConfig -replace '\\','/'
        $tokenSlash    = $TokenizerDir -replace '\\','/'
        $pySlash       = $(if ($pyCmd) { $pyPath -replace '\\','/' } else { 'python' })
        $replacements = [ordered]@{
            '{{SKILL_DIR}}'             = $skillSlash
            '{{SERVER_PY}}'             = $serverSlash
            '{{SERVER_CWD}}'            = $serverCwd
            '{{STRATA_HOME}}'           = $homeSlash
            '{{STRATA_COMPONENTS_DIR}}' = "$homeSlash/components"
            '{{MODEL_CONFIG}}'          = $configSlash
            '{{TOKENIZER_DIR}}'         = $tokenSlash
            '{{PYTHON_EXE}}'            = $pySlash
            '{{DEFAULT_MODEL_KEY}}'     = $ModelKey
            '{{DEFAULT_MODEL_ALIAS}}'   = $ModelAlias
            '{{PEER_SKILL_DIR}}'        = $peerSlash
        }
        $out = $templateText
        foreach ($k in $replacements.Keys) { $out = $out.Replace($k, [string]$replacements[$k]) }
        $left = [regex]::Matches($out, '\{\{[A-Z_]+\}\}') | ForEach-Object { $_.Value } | Select-Object -Unique
        if ($left) {
            Write-Fail "占位符替换不完整，剩余：$($left -join ', ')"
            Save-Log
            exit 2
        }
        [System.IO.File]::WriteAllText($configPath, $out, (New-Object System.Text.UTF8Encoding($false)))
        $metaKeys = @()
        try {
            $newObj = $out | ConvertFrom-Json
            $metaKeys = @((Get-KeySet $newObj) | Where-Object { $_ -like '$*' })
        } catch {}
        Write-Ok "已生成 config.json：$configPath"
        Write-Info "  占位符替换：$($replacements.Keys.Count) 项全部完成"
        if ($metaKeys.Count -gt 0) {
            Write-Info "  模板元字段（$ 开头，已原样保留）：$($metaKeys -join ', ')"
        }
    }
}

# ── 步骤 6：计划任务 ────────────────────────────────────────────────────────
if ($SkipTask) {
    Write-Skip "步骤 6：按 -SkipTask 跳过计划任务注册/更新"
} elseif ($DryRun) {
    Write-Skip "DryRun：跳过计划任务注册/更新（$TaskName）"
} else {
    Write-Info "步骤 6：注册/更新计划任务 $TaskName"
    $pyw = ''
    if ($pyCmd) {
        $cand = Join-Path (Split-Path -Parent $pyPath) 'pythonw.exe'
        if (Test-Path -LiteralPath $cand -PathType Leaf) { $pyw = $cand }
    }
    if (-not $pyw) {
        $c = Get-Command pythonw.exe -ErrorAction SilentlyContinue
        if ($c) { $pyw = $c.Source }
    }
    if (-not $pyw) { $pyw = $PythonExe }
    $script = Join-Path $SkillDir 'scripts\watchdog_service.py'
    try {
        $action   = New-ScheduledTaskAction -Execute $pyw -Argument ('"' + $script + '"')
        $trigger  = New-ScheduledTaskTrigger -AtLogOn
        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
        if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
            Set-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings | Out-Null
            Write-Info "  已更新既有计划任务：$TaskName"
        } else {
            Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Description 'STRATA 守夜人：按需加载/卸载本地模型，暴露 OpenAI 兼容代理 :11500' | Out-Null
            Write-Info "  已注册新计划任务：$TaskName"
        }
        Write-Ok "步骤 6：计划任务就绪（$pyw）"
    } catch {
        Write-Warn "计划任务注册失败（不阻断升级，但需人工处理）：$($_.Exception.Message)"
    }
}

# ── 步骤 7：验证（仓库 ↔ 部署哈希对账闸）────────────────────────────────────
$parityScript = Join-Path $ScriptDir 'verify-deploy-parity.ps1'
$parityOk = $false
$parityDetail = ''
if ($DryRun) {
    Write-Skip "DryRun：跳过哈希对账验证"
} else {
    Write-Info "步骤 7：仓库 ↔ 部署哈希对账验证"
    $parityRes = Invoke-Script @('-NoProfile','-ExecutionPolicy','Bypass','-File', $parityScript,
                                '-SkillDir', $SkillDir, '-SourceRoot', $SourceRoot)
    $parityOut = $parityRes.Output
    $parityRc = $parityRes.ExitCode
    $parityOut | ForEach-Object { Write-Info "  $_" }
    $parityDetail = ($parityOut | Out-String)
    if ($parityRc -eq 0) {
        $parityOk = $true
        Write-Ok "步骤 7：哈希对账全部一致"
    } else {
        Write-Fail "步骤 7：哈希对账失败（verify-deploy-parity 退出码 $parityRc）"
    }
}

# ── 步骤 7b：V2 包树自检（语法 + 可导入性，与安装器同口径）────────────────
# 安装器（install-watchdog-bom.ps1）在复制包树后立刻做这两道自检；升级路径必须
# 同样做 —— 否则升级位上可能装着一份编译不过 / 导不进来的代码，升级却报「成功」。
#   7b-1 语法自检：py_compile 全部包内 .py（cfile 写临时目录，不往部署位写 __pycache__）
#   7b-2 可导入性自检：<SkillDir> 塞进 sys.path 后 import watchdog.app.bootstrap，
#        并断言 watchdog.__path__ 里含我们那一段（挡住同名第三方包遮蔽）
# 任一失败 ⇒ $parityOk = $false ⇒ 走既有自动回滚流程（升级失败）。
if ($DryRun) {
    Write-Skip "步骤 7b：DryRun 跳过 V2 包树自检"
} elseif (-not $pyCmd) {
    Write-Warn "步骤 7b：Python 不可用（$PythonExe），跳过 V2 包树自检"
} else {
    $packageDst = Join-Path $SkillDir 'watchdog'
    $packagePyFiles = @()
    if (Test-Path -LiteralPath $packageDst -PathType Container) {
        $packagePyFiles = @(Get-ChildItem -LiteralPath $packageDst -Recurse -File -Filter '*.py' -Force | ForEach-Object { $_.FullName })
    }
    if ($packagePyFiles.Count -eq 0) {
        Write-Fail "步骤 7b：部署位没有 V2 包树（$packageDst），V2 模块不可导入"
        $parityOk = $false
    } else {
        # 7b-1 py_compile（cfile 指向临时目录，避免在部署位留下 __pycache__）
        $pkgCompileCode = @'
import os, sys, py_compile, tempfile
files = sys.argv[1:]
tmp = tempfile.mkdtemp(prefix="wd-pkgcompile-")
bad = []
for i, f in enumerate(files):
    try:
        py_compile.compile(f, cfile=os.path.join(tmp, "%04d.pyc" % i), doraise=True)
    except Exception as e:
        bad.append("%s :: %s" % (f, e))
if bad:
    print("PYCOMPILE_FAIL")
    for b in bad:
        print(b)
    sys.exit(1)
print("PYCOMPILE_OK %d" % len(files))
'@
        $tmpPy = Join-Path $env:TEMP ("wd_pkgcompile_{0}.py" -f $Stamp)
        [System.IO.File]::WriteAllText($tmpPy, $pkgCompileCode, (New-Object System.Text.UTF8Encoding($false)))
        $compileRes = Invoke-PythonSafe -PyArgs (@($tmpPy) + @($packagePyFiles))
        Remove-Item -LiteralPath $tmpPy -Force -ErrorAction SilentlyContinue
        $compileRes.Output | ForEach-Object { Write-Info "  py_compile: $_" }
        if ($compileRes.ExitCode -ne 0) {
            Write-Fail "步骤 7b：V2 包树 py_compile 语法自检失败（$($packagePyFiles.Count) 个文件）"
            $parityOk = $false
        } else {
            Write-Ok "步骤 7b：V2 包树 py_compile 语法自检通过（$($packagePyFiles.Count) 个文件）"
        }

        # 7b-2 可导入性自检（bootstrap.py 还没落地时跳过，不算失败）
        $bootstrapPy = Join-Path $packageDst 'app\bootstrap.py'
        if (-not (Test-Path -LiteralPath $bootstrapPy -PathType Leaf)) {
            Write-Skip "步骤 7b：$bootstrapPy 还不存在（并行开发中），跳过可导入性自检"
        } else {
            # 路径用 argv 传（不拼进代码字符串），避免路径里带引号/反斜杠时解析歧义
            $probe = @'
import sys
skill_dir, package_dst = sys.argv[1], sys.argv[2]
sys.path.insert(0, skill_dir)
import watchdog
_want = package_dst.replace(chr(92), '/').rstrip('/')
_paths = [str(x).replace(chr(92), '/') for x in watchdog.__path__]
if not any(p.rstrip('/').endswith(_want) for p in _paths):
    sys.stderr.write('SHADOWED watchdog.__path__ = ' + repr(_paths) + chr(10))
    sys.exit(3)
import watchdog.app.bootstrap
'@
            # -B：不写 .pyc —— 自检不该在部署位留下 __pycache__（哈希对账要逐字节对得上）
            $probeRes = Invoke-PythonSafe -PyArgs (@('-B', '-c', $probe, $SkillDir, $packageDst))
            if ($probeRes.ExitCode -eq 3) {
                Write-Fail "步骤 7b：V2 包树被同名第三方包遮蔽（sys.path 里存在带 __init__.py 的 watchdog）：$packageDst"
                $parityOk = $false
            } elseif ($probeRes.ExitCode -ne 0) {
                Write-Fail "步骤 7b：V2 包树可导入性自检失败（import watchdog.app.bootstrap 报错）"
                $probeRes.Output | ForEach-Object { Write-Info "  import: $_" }
                $parityOk = $false
            } else {
                Write-Ok "步骤 7b：V2 包树可导入性自检通过：import watchdog.app.bootstrap"
            }
        }
    }
    if (-not $parityOk) {
        Write-Fail "步骤 7b：V2 包树自检失败 ⇒ 升级失败（走自动回滚流程；回滚不删除部署位的包树副本，V1 脚本不引用它）"
    }
}
# ── 失败自动回滚 ────────────────────────────────────────────────────────────
if (-not $parityOk -and -not $DryRun) {
    Write-Fail "升级失败：进入自动回滚流程"
    $rollbackScript = Join-Path $ScriptDir 'rollback.ps1'
    $rbLabel = $BackupLabel
    if ([string]::IsNullOrWhiteSpace($rbLabel) -and $effectiveBackupDir) {
        $rbLabel = Split-Path -Leaf $effectiveBackupDir
    }
    if (-not [string]::IsNullOrWhiteSpace($rbLabel)) {
        Write-Info "调用 rollback.ps1 -BackupLabel $rbLabel"
        $rbArgs = @('-NoProfile','-ExecutionPolicy','Bypass','-File', $rollbackScript,
                    '-SkillDir', $SkillDir, '-BackupLabel', $rbLabel, '-BackupRoot', $BackupRoot)
        if ($SkipTask) { $rbArgs += '-SkipTask' }
        $rbRes = Invoke-Script $rbArgs
        $rbRes.Output | ForEach-Object { Write-Host $_ }
        $rbRc = $rbRes.ExitCode
        if ($rbRc -eq 0) {
            Write-Ok "自动回滚成功（退出码 0），已恢复到升级前状态"
        } else {
            Write-Fail "自动回滚失败（退出码 $rbRc），需人工介入。备份仍在：$(Join-Path $BackupRoot $rbLabel)"
        }
    } else {
        Write-Fail "无可用备份标签，无法自动回滚"
    }
    Save-Log
    exit 1
}

Save-Log
if ($DryRun) {
    Write-Host ""
    Write-Host "[干跑完成] 未修改任何文件。日志：$LogPath"
    exit 3
}
Write-Host ""
Write-Ok "升级完成。对账一致。"
Write-Host "日志：$LogPath"
Write-Host "备份：$(if ($effectiveBackupDir) { $effectiveBackupDir } else { '(复用指定备份)' })"
exit 0
