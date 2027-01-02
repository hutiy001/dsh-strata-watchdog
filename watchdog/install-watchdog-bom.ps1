<#
.SYNOPSIS
安装/更新 STRATA 守夜人（把仓库里的 watchdog 目录部署到指定技能目录）。

.DESCRIPTION
- 复制 scripts/ 与 _local_guardrails/ 到目标技能目录及其同级目录；
- 复制 V2 python 包树到 <SkillDir>\watchdog\（ADR-013 决策 1）；
- 用 config.example.json 生成 config.json，替换其中的路径占位符；
- 注册 Windows 计划任务，登录时自动用 pythonw 启动 watchdog_service.py。

.PARAMETER SkillDir
目标技能目录（例如 C:/Users/<你>/.workbuddy/skills/strata-local-autopilot）。

.PARAMETER ServerPy
STRATA 的 serve/server.py 绝对路径。

.PARAMETER StrataHome
STRATA 数据根目录（含 components 与 home）。

.PARAMETER ModelConfig
home 目录下的 STRATA 模型配置 json 路径。

.PARAMETER TokenizerDir
模型 pack/tokenizer 目录。

.PARAMETER PythonExe
Python 解释器路径（必须能运行标准库）。

.PARAMETER PeerSkillDir
对侧 llama/Unsloth 守夜人技能目录，用于单卡互斥；默认与 SkillDir 同级。

.EXAMPLE
.\install-watchdog.ps1 -SkillDir "C:\Users\<你>\.workbuddy\skills\strata-local-autopilot" `
  -ServerPy "F:\StrataData\components\control\0.1.75.2\serve\server.py" `
  -StrataHome "F:\StrataData" `
  -ModelConfig "F:\StrataData\home\strata-<你的模型>.json" `
  -TokenizerDir "F:\AI\models\<你的模型>\pack\tokenizer"
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory = $true)][string]$SkillDir,
  [Parameter(Mandatory = $true)][string]$ServerPy,
  [Parameter(Mandatory = $true)][string]$StrataHome,
  [Parameter(Mandatory = $true)][string]$ModelConfig,
  [Parameter(Mandatory = $true)][string]$TokenizerDir,
  [string]$ModelKey = "qwen4-gsq-rco-official-iq3xs",
  [string]$ModelAlias = "$ModelKey,Qwen4-35B-A3B,qwen4-q4km-ngramq8,strata",
  [string]$PeerSkillDir = "",
  [string]$PythonExe = "python",
  [string]$TaskName = "StrataLocalWatchdog",
  [switch]$SkipTask
)

$ErrorActionPreference = "Stop"
$Src = Split-Path -Parent $MyInvocation.MyCommand.Path   # 本脚本就放在 watchdog/ 目录内

function To-Slash([string]$p) { return ($p -replace '\\', '/') }

if (-not (Test-Path (Join-Path $Src "scripts\watchdog_service.py"))) {
  throw "安装内容不完整：找不到 scripts\watchdog_service.py（请确认 watchdog 目录完整）"
}
foreach ($p in @($ServerPy, $StrataHome, $ModelConfig, $TokenizerDir)) {
  if (-not (Test-Path $p)) { throw "找不到路径：$p" }
}

New-Item -ItemType Directory -Path $SkillDir -Force | Out-Null
foreach ($sub in @("scripts", "runtime", "logs", "_STATE")) {
  New-Item -ItemType Directory -Path (Join-Path $SkillDir $sub) -Force | Out-Null
}

# 守夜人通过 SKILL_DIR.parent / "_local_guardrails" 找护栏，必须放在技能目录的同级。
$sharedDir = Join-Path (Split-Path -Parent $SkillDir) "_local_guardrails"
New-Item -ItemType Directory -Path $sharedDir -Force | Out-Null
Copy-Item (Join-Path $Src "_local_guardrails\*.py") $sharedDir -Force
Copy-Item (Join-Path $Src "scripts\*.py") (Join-Path $SkillDir "scripts") -Force

# ── ADR-013 决策 1：V2 python 包树随安装器落到 <SkillDir>\watchdog\ ────────
# 为什么必须复制整棵包树：
#   V2 的新代码（app/bootstrap.py、app/application.py 等）用**绝对包名**互相 import
#   （from watchdog.context.engine import ...），所以部署位上必须有一棵可导入的
#   `watchdog` 包。包根就是 <SkillDir>：把 <SkillDir> 塞进 sys.path 后，
#   `import watchdog.app.bootstrap` 走**命名空间包**机制（watchdog/ 没有
#   __init__.py，子包各自有 __init__.py）——这是唯一能在「复制即运行」（ADR-012）
#   且不写死绝对路径的前提下拿到绝对包名的办法。
#
# 排除项（任何层级命中即排除）：
#   scripts\     —— 已单独复制到 <SkillDir>\scripts\（计划任务入口 scripts\watchdog_service.py
#                   路径不变，是一等公民，不能被包树覆盖或搬走）
#   tests\       —— 只在仓库跑，不进部署位
#   logs\ runtime\ _STATE\  —— 运行期产物/状态目录
#   __pycache__\ —— 字节码缓存，重新生成
#   _local_guardrails\ —— **绝不能进包树**：护栏的真源只有技能目录同级那一份
#                   （ADR-011 决策 2「单一真源」），包树里放一份就等于复制了冻结面，
#                   哈希闸（check_frozen_surface.py）只认一个真源。
$PackageSubpackages = @(
  "adapters", "app", "compatibility", "context", "control",
  "infrastructure", "intelligence", "lifecycle", "proxy", "resources"
)
$PackageExcludeDirs = @(
  "scripts", "tests", "logs", "runtime", "_STATE", "__pycache__", "_local_guardrails"
)
$packageDst = Join-Path $SkillDir "watchdog"
$packageFiles = 0
$packagePy = 0
$packageMissing = @()
foreach ($pkg in $PackageSubpackages) {
  $pkgSrc = Join-Path $Src $pkg
  if (-not (Test-Path -LiteralPath $pkgSrc -PathType Container)) {
    $packageMissing += $pkg
    continue
  }
  # 递归收集该子包下的全部文件（保持相对目录结构），排除名单逐层判定
  # 注意：相对路径要相对**包根**（$Src = 仓库的 watchdog/ 目录）算，不能相对子包算，
  # 否则 control\admin_api.py 会变成 admin_api.py（扁平化 + 同名互相覆盖）。
  # 复制的是**全部文件**（不只 .py）：搭台工具 stage_deploy_layout.py 用同一口径，
  # 两边对账（verify-deploy-parity.ps1）才对得上；将来子包里放 .json 模板也不会漏。
  $files = @(Get-ChildItem -LiteralPath $pkgSrc -Recurse -File -Force)
  foreach ($f in $files) {
    $rel = $f.FullName.Substring($Src.Length).TrimStart([char]'\', [char]'/')
    $parts = @($rel -split '[\\/]')
    # 末段是文件名，不参与目录排除判定；根目录下的文件（只有 1 段）没有目录段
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
      New-Item -ItemType Directory -Path $dstDir -Force | Out-Null
    }
    Copy-Item -LiteralPath $f.FullName -Destination $dst -Force
    $packageFiles = $packageFiles + 1
    if ($f.Extension -eq ".py") { $packagePy = $packagePy + 1 }
  }
}
Write-Host "已复制 V2 包树到 $packageDst（$packageFiles 个文件，其中 $packagePy 个 .py；$($PackageSubpackages.Count - $packageMissing.Count)/$($PackageSubpackages.Count) 个子包）"
if ($packageMissing.Count -gt 0) {
  Write-Host "[告警] 仓库里缺少子包（并行开发中，未落地）：$($packageMissing -join ', ')"
}

# ── ADR-013 决策 5：V2 包树语法自检 ───────────────────────────────────────
# 包树里的 .py 也必须能编译：装不上去、装上去跑不起来都等于没装。
# 这一步只做语法检查（py_compile），不执行包里的代码。
$packagePy = @()
if (Test-Path -LiteralPath $packageDst -PathType Container) {
  $packagePy = @(Get-ChildItem -LiteralPath $packageDst -Recurse -File -Filter "*.py" -Force | ForEach-Object { $_.FullName })
}
if ($packagePy.Count -gt 0) {
  # py_compile 默认会把 .pyc 写在源文件旁边（<SkillDir>\watchdog\...\__pycache__），
  # 那等于往部署位里塞自检产物：把 PYTHONPYCACHEPREFIX 指到临时目录，
  # 编译完再恢复原环境变量（原来没设过就整个删掉，不留一个不受控的
  # 环境变量给后续进程）。
  $pycachePrefix = Join-Path ([System.IO.Path]::GetTempPath()) ("wd-pycache-" + [guid]::NewGuid().ToString("N"))
  $oldPycachePrefix = $env:PYTHONPYCACHEPREFIX
  $compileExit = 1
  try {
    $env:PYTHONPYCACHEPREFIX = $pycachePrefix
    & $PythonExe -m py_compile @packagePy
    $compileExit = $LASTEXITCODE
  } finally {
    if ($null -eq $oldPycachePrefix) {
      Remove-Item Env:PYTHONPYCACHEPREFIX -ErrorAction SilentlyContinue
    } else {
      $env:PYTHONPYCACHEPREFIX = $oldPycachePrefix
    }
    Remove-Item -LiteralPath $pycachePrefix -Recurse -Force -ErrorAction SilentlyContinue
  }
  if ($compileExit -ne 0) { throw "V2 包树 Python 语法自检失败，请检查 $packageDst" }
  Write-Host "V2 包树 Python 语法自检通过：$($packagePy.Count) 个文件"
}

# ── ADR-013 决策 5：包树可导入性自检 ───────────────────────────────────────
# 把 <SkillDir> 塞进 sys.path 后 import watchdog.app.bootstrap。
# bootstrap.py 还没落地（并行开发中）→ 跳过并明确报出，**不算安装失败**；
# 落地了但导入失败 → 安装失败（装出来的包树跑不起来，等于没装）。
$bootstrapPy = Join-Path $packageDst "app\bootstrap.py"
if (Test-Path -LiteralPath $bootstrapPy -PathType Leaf) {
  $probe = @"
import sys
sys.path.insert(0, r'$SkillDir')
import watchdog
_want = r'$packageDst'.replace(chr(92), '/').rstrip('/')
_paths = [str(x).replace(chr(92), '/') for x in watchdog.__path__]
if not any(p.rstrip('/').endswith(_want) for p in _paths):
    sys.stderr.write('SHADOWED watchdog.__path__ = ' + repr(_paths) + chr(10))
    sys.exit(3)
import watchdog.app.bootstrap
"@
  # -B：不写 .pyc —— 自检不该在部署位留下 __pycache__
  # （哈希对账要逐字节对得上，只允许有「复制过去的源文件」）。
  & $PythonExe -B -c $probe
  if ($LASTEXITCODE -eq 3) {
    throw "包树被同名第三方包遮蔽（sys.path 里存在带 __init__.py 的 watchdog）：$packageDst"
  }
  if ($LASTEXITCODE -ne 0) {
    throw "V2 包树可导入性自检失败（import watchdog.app.bootstrap 报错），请检查 $packageDst"
  }
  Write-Host "V2 包树可导入性自检通过：import watchdog.app.bootstrap"
} else {
  Write-Host "[跳过] V2 包树可导入性自检：$bootstrapPy 还不存在（并行开发中）"
}

$skillSlash    = To-Slash $SkillDir
$serverSlash   = To-Slash $ServerPy
$serverCwd     = To-Slash (Split-Path -Parent (Split-Path -Parent $ServerPy))
$homeSlash     = To-Slash $StrataHome
$configSlash   = To-Slash $ModelConfig
$tokenSlash    = To-Slash $TokenizerDir
$pySlash       = To-Slash $PythonExe
if (-not $PeerSkillDir) { $PeerSkillDir = Join-Path (Split-Path -Parent $SkillDir) "llama-local-autopilot" }
$peerSlash     = To-Slash $PeerSkillDir

$tpl = Get-Content (Join-Path $Src "config.example.json") -Raw -Encoding UTF8
$replacements = @{
  "{{SKILL_DIR}}"            = $skillSlash
  "{{SERVER_PY}}"            = $serverSlash
  "{{SERVER_CWD}}"           = $serverCwd
  "{{STRATA_HOME}}"          = $homeSlash
  "{{STRATA_COMPONENTS_DIR}}"= "$homeSlash/components"
  "{{MODEL_CONFIG}}"         = $configSlash
  "{{TOKENIZER_DIR}}"        = $tokenSlash
  "{{PYTHON_EXE}}"           = $pySlash
  "{{DEFAULT_MODEL_KEY}}"    = $ModelKey
  "{{DEFAULT_MODEL_ALIAS}}"  = $ModelAlias
  "{{PEER_SKILL_DIR}}"       = $peerSlash
}
foreach ($k in $replacements.Keys) { $tpl = $tpl.Replace($k, [string]$replacements[$k]) }
$configPath = Join-Path $SkillDir "config.json"
# 不覆盖用户已有配置：保留历史调参；需要重置时手工删掉 config.json 再跑。
if (Test-Path $configPath) {
  Write-Host "保留现有 config.json（不覆盖）：$configPath"
} else {
  [System.IO.File]::WriteAllText($configPath, $tpl, (New-Object System.Text.UTF8Encoding($false)))
  Write-Host "已生成配置：$configPath"
}

& $PythonExe -m py_compile (Join-Path $SkillDir "scripts\watchdog_service.py") (Join-Path $SkillDir "scripts\strata_lifecycle.py")
if ($LASTEXITCODE -ne 0) { throw "Python 语法自检失败，请检查 PythonExe：$PythonExe" }
Write-Host "Python 语法自检通过：$PythonExe"

if (-not $SkipTask) {
  try {
    $pyw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
    if (-not $pyw) { $pyw = Join-Path (Split-Path -Parent (Get-Command $PythonExe).Source) "pythonw.exe" }
  } catch { $pyw = $PythonExe }
  if (-not (Test-Path $pyw)) { $pyw = $PythonExe }

  $script = Join-Path $SkillDir "scripts\watchdog_service.py"
  $action = New-ScheduledTaskAction -Execute $pyw -Argument ('"' + $script + '"')
  $trigger = New-ScheduledTaskTrigger -AtLogOn
  $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
  if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Set-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings | Out-Null
    Write-Host "已更新计划任务：$TaskName"
  } else {
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Description "STRATA 守夜人：按需加载/卸载本地模型，暴露 OpenAI 兼容代理 :11500" | Out-Null
    Write-Host "已注册计划任务：$TaskName"
  }
  Start-ScheduledTask -TaskName $TaskName
  Write-Host "已启动计划任务。查看日志：$(Join-Path $SkillDir 'logs\service.log')"
}
