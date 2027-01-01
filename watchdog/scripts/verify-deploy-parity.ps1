<#
.SYNOPSIS
    「仓库 ↔ 部署哈希对账闸」：比对仓库源文件与线上部署文件的 SHA256。

.DESCRIPTION
    实现 ADR-011 §3 的「仓库 ↔ 部署哈希对账闸」（CI 门禁语义）与《DSH STRATA Watchdog V2.1 最终架构基线》§19。

    比对两组：
      A) 仓库 <SourceRoot>\_local_guardrails\*.py  ↔  部署 <SkillDir>\..\_local_guardrails\*.py
         （与技能目录同级的共享护栏，V1 硬布局契约：守夜人按 SKILL_DIR.parent/_local_guardrails 解析）
      B) 仓库 <SourceRoot>\scripts\*.py              ↔  部署 <SkillDir>\scripts\*.py

    每项输出：文件、仓库 SHA、部署 SHA、状态、字节数。
    状态取值：MATCH / DIFF / MISSING_DEPLOY / MISSING_REPO。

    退出码（CI 门禁语义）：
      0 = 全部一致
      1 = 存在任何差异（DIFF / MISSING_DEPLOY / MISSING_REPO）
      2 = 参数或环境错误（目录不存在等）

    只读：不修改任何文件。

.PARAMETER SkillDir
    部署技能目录。默认 C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot。
.PARAMETER SourceRoot
    仓库侧 watchdog 源根目录（含 scripts\ 与 _local_guardrails\）。默认取本脚本上级目录。
.PARAMETER Json
    输出机器可读 JSON：{ok: bool, checked: n, mismatches: [...], items: [...]}。
.PARAMETER Quiet
    静默模式：不打印逐项明细，只输出结论（-Json 时 JSON 仍完整输出）。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\watchdog\scripts\verify-deploy-parity.ps1
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\watchdog\scripts\verify-deploy-parity.ps1 -Json -Quiet
#>
[CmdletBinding()]
param(
    [string]$SkillDir = 'C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot',
    [string]$SourceRoot = '',
    [switch]$Json,
    [switch]$Quiet
)

$ErrorActionPreference = 'Stop'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if ([string]::IsNullOrWhiteSpace($SourceRoot)) { $SourceRoot = Split-Path -Parent $ScriptDir }

function Write-Line([string]$m) { if (-not $Quiet) { Write-Info $m } }

# -Json 时 stdout 必须保持纯 JSON（可直接 ConvertFrom-Json / jq 解析），
# 因此所有人类可读提示改写 stderr；非 -Json 模式仍走 Write-Host 走 stdout。
function Write-Info([string]$m) {
    if ($Json) { [Console]::Error.WriteLine($m) } else { Write-Host $m }
}

if (-not (Test-Path -LiteralPath $SourceRoot -PathType Container)) {
    Write-Info "[失败] 仓库源目录不存在：$SourceRoot"
    exit 2
}
if (-not (Test-Path -LiteralPath $SkillDir -PathType Container)) {
    Write-Info "[失败] 部署技能目录不存在：$SkillDir"
    exit 2
}
$SourceRoot = (Resolve-Path -LiteralPath $SourceRoot).ProviderPath
$SkillDir   = (Resolve-Path -LiteralPath $SkillDir).ProviderPath
$SkillParent = Split-Path -Parent $SkillDir

$repoGuardrails = Join-Path $SourceRoot '_local_guardrails'
$repoScripts    = Join-Path $SourceRoot 'scripts'
$depGuardrails  = Join-Path $SkillParent '_local_guardrails'
$depScripts     = Join-Path $SkillDir 'scripts'

$groups = @(
    @{ name = 'guardrails'; repo = $repoGuardrails; deploy = $depGuardrails },
    @{ name = 'scripts';    repo = $repoScripts;    deploy = $depScripts }
)

$items = @()
foreach ($g in $groups) {
    $repoFiles = @()
    if (Test-Path -LiteralPath $g.repo -PathType Container) {
        $repoFiles = @(Get-ChildItem -LiteralPath $g.repo -File -Filter '*.py' -Force | Sort-Object Name)
    }
    foreach ($rf in $repoFiles) {
        $dp = Join-Path $g.deploy $rf.Name
        $repoSha = (Get-FileHash -LiteralPath $rf.FullName -Algorithm SHA256).Hash
        $repoLen = [int64]$rf.Length
        if (-not (Test-Path -LiteralPath $dp -PathType Leaf)) {
            $items += [pscustomobject]@{
                group = $g.name; file = $rf.Name
                repo_path = $rf.FullName; deploy_path = $dp
                repo_sha256 = $repoSha; deploy_sha256 = $null
                repo_bytes = $repoLen;   deploy_bytes = $null
                status = 'MISSING_DEPLOY'
            }
            continue
        }
        $df = Get-Item -LiteralPath $dp
        $depSha = (Get-FileHash -LiteralPath $dp -Algorithm SHA256).Hash
        $status = if ($depSha -eq $repoSha) { 'MATCH' } else { 'DIFF' }
        $items += [pscustomobject]@{
            group = $g.name; file = $rf.Name
            repo_path = $rf.FullName; deploy_path = $dp
            repo_sha256 = $repoSha; deploy_sha256 = $depSha
            repo_bytes = $repoLen;   deploy_bytes = [int64]$df.Length
            status = $status
        }
    }
    # 部署侧多出来的文件（仓库没有）→ MISSING_REPO
    if (Test-Path -LiteralPath $g.deploy -PathType Container) {
        $depFiles = @(Get-ChildItem -LiteralPath $g.deploy -File -Filter '*.py' -Force | Sort-Object Name)
        foreach ($df in $depFiles) {
            $rp = Join-Path $g.repo $df.Name
            if (-not (Test-Path -LiteralPath $rp -PathType Leaf)) {
                $items += [pscustomobject]@{
                    group = $g.name; file = $df.Name
                    repo_path = $rp; deploy_path = $df.FullName
                    repo_sha256 = $null; deploy_sha256 = (Get-FileHash -LiteralPath $df.FullName -Algorithm SHA256).Hash
                    repo_bytes = $null; deploy_bytes = [int64]$df.Length
                    status = 'MISSING_REPO'
                }
            }
        }
    }
}

$mismatches = @($items | Where-Object { $_.status -ne 'MATCH' })
$ok = ($mismatches.Count -eq 0) -and ($items.Count -gt 0)

Write-Line "仓库 ↔ 部署哈希对账"
Write-Line "  仓库源根：$SourceRoot"
Write-Line "  部署目录：$SkillDir"
Write-Line "  护栏部署：$depGuardrails"
Write-Line ""
Write-Line ("{0,-11} {1,-24} {2,-18} {3,-18} {4,10}" -f '状态','文件','仓库SHA(前16)','部署SHA(前16)','字节')
foreach ($it in $items) {
    $rs = if ($it.repo_sha256) { $it.repo_sha256.Substring(0,16) } else { '-' }
    $ds = if ($it.deploy_sha256) { $it.deploy_sha256.Substring(0,16) } else { '-' }
    $sz = if ($null -ne $it.deploy_bytes) { $it.deploy_bytes } elseif ($null -ne $it.repo_bytes) { $it.repo_bytes } else { 0 }
    Write-Line ("{0,-11} {1,-24} {2,-18} {3,-18} {4,10}" -f $it.status, ("{0}/{1}" -f $it.group, $it.file), $rs, $ds, $sz)
}

$exit = if ($ok) { 0 } elseif ($items.Count -eq 0) { 2 } else { 1 }
if (-not $Quiet) {
    Write-Line ""
    Write-Line "检查项：$($items.Count)  不一致：$($mismatches.Count)"
}
if ($ok) { Write-Info "[通过] 仓库 ↔ 部署完全一致（$($items.Count) 项）" }
else { Write-Info "[失败] 存在 $($mismatches.Count) 项差异（门禁 FAIL）" }

if ($Json) {
    $obj = [ordered]@{
        ok = [bool]$ok
        checked = $items.Count
        mismatches = @($mismatches | ForEach-Object {
            [ordered]@{ group=$_.group; file=$_.file; status=$_.status; repo_sha256=$_.repo_sha256; deploy_sha256=$_.deploy_sha256 }
        })
        items = @($items | ForEach-Object {
            [ordered]@{
                group=$_.group; file=$_.file; status=$_.status
                repo_path=$_.repo_path; deploy_path=$_.deploy_path
                repo_sha256=$_.repo_sha256; deploy_sha256=$_.deploy_sha256
                repo_bytes=$_.repo_bytes; deploy_bytes=$_.deploy_bytes
            }
        })
        source_root = $SourceRoot
        skill_dir = $SkillDir
        exit_code = $exit
    }
    # JSON 写 stdout（纯净），人类提示已在 Write-Info 里分流到 stderr
    # 注意：变量名必须用 $jsonText，不能用 $json —— PowerShell 变量名大小写不敏感，
    # $json 会与 -Json 开关参数 $Json 是同一个变量，赋值时会被强制转换成
    # SwitchParameter 并抛 "Cannot convert value System.String to type SwitchParameter"。
    $jsonText = $obj | ConvertTo-Json -Depth 6
    [Console]::Out.WriteLine($jsonText)
}
exit $exit
