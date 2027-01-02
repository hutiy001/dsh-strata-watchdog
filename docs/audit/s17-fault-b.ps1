# §17.5.2 场景B 端口占用（独立重跑，逐步打点）
$ErrorActionPreference = 'Continue'
$RT = 'C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot\runtime'
$OUT = 'C:\Users\Administrator\Documents\deepseek-harness\default-workspace\dsh-strata-watchdog\docs\audit\s17-fault-b-results.json'
$req = "$RT\request.json"; $hbF = "$RT\heartbeat.json"
function Log($m) { Write-Host ("[{0}] {1}" -f (Get-Date -Format HH:mm:ss), $m) }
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
try {
  # 1) 停引擎
  Log "stop engine"
  Write-Req @{ action = 'stopped'; last_use = 0 }
  $res.stopped = Wait-HB { param($h) -not $h.running } 120
  Log "stopped=$($res.stopped)"
  Start-Sleep -Seconds 3

  # 2) 占住 11501
  $listener = New-Object System.Net.Sockets.TcpListener([Net.IPAddress]::Loopback, 11501)
  $listener.Start()
  $res.port_occupied = $true
  Log "port 11501 occupied"

  # 3) request start → 应加载失败（bind 冲突），状态不得悬挂
  Write-Req @{ action = 'start'; last_use = 0; model_key = 'qwen4-gsq-rco-uncensored-iq3xs' }
  Start-Sleep -Seconds 80
  $h = Read-HB
  $res.still_not_running = (-not $h.running)
  $res.heartbeat_has_running_field = ($null -ne $h.running)
  $res.strata_orphans = @(Get-Process -Name 'strata' -ErrorAction SilentlyContinue).Count
  $res.serve_orphans = @(Get-Process -Name 'python' -ErrorAction SilentlyContinue).Count
  Log "after 80s: not_running=$($res.still_not_running) strata_orphans=$($res.strata_orphans) serve_orphans=$($res.serve_orphans)"

  # 4) 释放端口 → 应恢复
  $listener.Stop()
  Log "port released, waiting recovery"
  $res.recovered_after_release = Wait-HB { param($h) $h.running -and $h.healthy } 420
  Log "recovered=$($res.recovered_after_release)"
} catch {
  Log "EXCEPTION: $_"
  $res.error = "$_"
} finally {
  try { if ($listener) { $listener.Stop() } } catch {}
  $res | ConvertTo-Json -Depth 4 | Set-Content $OUT -Encoding UTF8
  Log "WROTE $OUT"
}
