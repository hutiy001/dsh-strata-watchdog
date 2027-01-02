# §17.5.1/17.5.2 故障注入实机验收（引擎恢复 + 端口占用）
# 场景A kill serve：杀掉 server_pid（数据面代理保留）→ 验证 V2 识别 + 安全恢复/停止
# 场景B 端口占用：占住 11501 后 request start → 验证加载失败被优雅拒绝、不留残尸、
#                状态进入错误态而非悬挂；随后释放端口验证可恢复
# 输出 docs/audit/s17-fault-results.json
$ErrorActionPreference = 'Continue'
$SKILL = 'C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot'
$RT = "$SKILL\runtime"
$OUT = 'C:\Users\Administrator\Documents\deepseek-harness\default-workspace\dsh-strata-watchdog\docs\audit\s17-fault-results.json'
$req = "$RT\request.json"; $hbF = "$RT\heartbeat.json"
function Write-Req($o) { [IO.File]::WriteAllText($req, ($o | ConvertTo-Json -Compress), (New-Object System.Text.UTF8Encoding($false))) }
function Read-HB { try { Get-Content $hbF -Raw | ConvertFrom-Json } catch { $null } }
function Wait-HB($cond, $sec) {
  $t0 = Get-Date
  while (((Get-Date) - $t0).TotalSeconds -lt $sec) {
    Start-Sleep -Seconds 3
    $h = Read-HB
    if ($h -and (& $cond $h)) { return $true }
  }
  return $false
}
$res = [ordered]@{}

# ---- 场景A：kill serve ----
Write-Req @{ action = 'start'; last_use = 0; model_key = 'qwen4-gsq-rco-uncensored-iq3xs' }
$ok = Wait-HB { param($h) $h.running -and $h.healthy } 420
$res.reloaded = $ok
if ($ok) {
  $h = Read-HB; $spid = $h.server_pid
  $res.server_pid = $spid
  Start-Sleep -Seconds 5
  # 杀 serve（python 引擎服务进程），strata/strata-vision 留给 Job Object/补刀逻辑
  Stop-Process -Id $spid -Force -ErrorAction SilentlyContinue
  $killAt = Get-Date
  # V2 应识别 server 消失：heartbeat running 变 false（runner 下轮检测到端口/pid 消失）
  $detected = Wait-HB { param($h) -not $h.running } 120
  $res.A_detected = $detected
  $res.A_detect_sec = [math]::Round(((Get-Date) - $killAt).TotalSeconds, 1)
  # 随后 action=start（request.json 仍是 start）→ runner 应重新加载
  $recovered = Wait-HB { param($h) $h.running -and $h.healthy } 420
  $res.A_recovered = $recovered
  $res.A_recover_sec = if ($recovered) { [math]::Round(((Get-Date) - $killAt).TotalSeconds, 1) } else { $null }
}

# ---- 场景B：端口占用 ----
if ($res.A_recovered) {
  $h = Read-HB; $spid = $h.server_pid
  # 停引擎，空出 11501，再占住它
  Write-Req @{ action = 'stopped'; last_use = 0 }
  [void](Wait-HB { param($h) -not $h.running } 120)
  Start-Sleep -Seconds 3
  $listener = New-Object System.Net.Sockets.TcpListener([Net.IPAddress]::Loopback, 11501)
  $listener.Start()
  $res.B_port_occupied = $true
  Write-Req @{ action = 'start'; last_use = 0; model_key = 'qwen4-gsq-rco-uncensored-iq3xs' }
  Start-Sleep -Seconds 75   # 冷启动窗口内端口探测应失败
  $h = Read-HB
  $res.B_still_not_running = (-not $h.running)
  $strataAlive = @(Get-Process -Name 'strata' -ErrorAction SilentlyContinue).Count
  $res.B_strata_orphans = $strataAlive
  $listener.Stop()
  # 释放端口后应能恢复
  $recovered = Wait-HB { param($h) $h.running -and $h.healthy } 420
  $res.B_recovered_after_release = $recovered
}

$res | ConvertTo-Json -Depth 4 | Set-Content $OUT -Encoding UTF8
"DONE $($res | ConvertTo-Json -Compress)"
