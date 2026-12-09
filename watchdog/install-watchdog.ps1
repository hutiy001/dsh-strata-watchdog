<#
.SYNOPSIS
安装/更新 STRATA 守夜人（把仓库里的 watchdog 目录部署到指定技能目录）。

.DESCRIPTION
- 复制 scripts/ 与 _local_guardrails/ 到目标技能目录及其同级目录；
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
