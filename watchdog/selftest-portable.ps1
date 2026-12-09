<#
.SYNOPSIS
验证 STRATA 可移植守夜人包结构完整、脚本语法正确、配置模板无机器相关路径。
#>
[CmdletBinding()]
param([string]$PythonExe = "python")

$ErrorActionPreference = "Stop"
$Src = Split-Path -Parent $MyInvocation.MyCommand.Path   # 本脚本就放在 watchdog/ 目录内

$required = @(
  "scripts\watchdog_service.py",
  "scripts\strata_lifecycle.py",
  "scripts\strata_tokenizer.py",
  "scripts\selftest_strata_blocks.py",
  "scripts\selftest_strata_compact_sync.py",
  "_local_guardrails\guardrails.py",
  "_local_guardrails\external_state.py",
  "_local_guardrails\compact_blocks.py",
  "_local_guardrails\compact_archive.py",
  "config.example.json",
  "install-watchdog.ps1",
  "README.md"
)
foreach ($f in $required) {
  if (-not (Test-Path (Join-Path $Src $f))) { throw "缺少文件：$f" }
}
Write-Host "[PASS] $($required.Count) 个必需文件齐全"

& $PythonExe -m py_compile @(Get-ChildItem (Join-Path $Src "scripts") -Filter *.py | ForEach-Object { $_.FullName }) @(Get-ChildItem (Join-Path $Src "_local_guardrails") -Filter *.py | ForEach-Object { $_.FullName })
if ($LASTEXITCODE -ne 0) { throw "Python 语法编译失败" }
Write-Host "[PASS] 所有 Python 脚本语法正确"

$tpl = Get-Content (Join-Path $Src "config.example.json") -Raw -Encoding UTF8
$null = $tpl | ConvertFrom-Json
if ($tpl -match 'C:\\Users|F:\\AI|\.workbuddy|F:\\StrataData') { throw "配置模板含机器相关硬编码路径" }
Write-Host "[PASS] 配置模板 JSON 合法且无机器相关路径"

Write-Host "全部通过：STRATA 可移植守夜人包完整。"
