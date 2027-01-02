# §17.5.2 场景B 观察脚本（计划任务身份运行，在宿主 Job 外，bind-fail 团灭免疫）
$ErrorActionPreference = 'Continue'
$RT = 'C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot\runtime'
$OUT = 'C:\Users\Administrator\Documents\deepseek-harness\default-workspace\dsh-strata-watchdog\docs\audit\s17-fault-b-results.json'
$log = 'C:\Users\Administrator\Documents\deepseek-harness\default-workspace\dsh-strata-watchdog\docs\audit\s17-fault-b-trace.log'
function Log($m) { Add-Content $log ("[{0}] {1}" -f (Get-Date -Format 'HH:mm:ss.fff'), $m) }
function WB($o) { [IO.File]::WriteAllText("$RT\request.json", ($o | ConvertTo-Json -Compress), (New-Object System.Text.UTF8Encoding($false))) }
function HB { try { Get-Content "$RT\heartbeat.json" -Raw | ConvertFrom-Json } catch { $null } }
function Wait-HB($cond, $sec) {
  $t0 = Get-Date
  while (((Get-Date) - $t0).TotalSeconds -lt $sec) {
    Start-Sleep -Seconds 4
    $h = HB
    if ($h -and (& $cond $h)) { return $true }
  }
  return $false
}
Log "=== scenario B start ==="
$res = [ordered]@{}
try {
  # 0) 等当前引擎就绪或停止态稳定（可从任意状态出发：先停）
  WB @{ action = 'stopped'; last_use = 0 }
  $res.stopped = Wait-HB { param($h) -not $h.running } 120
  Start-Sleep 8   # 等 runner shutdown 收尾写完 request.json（避免竞态覆写）
  Log "stopped=$($res.stopped) req=$(Get-Content "$RT\request.json" -Raw)"

  # 1) 占住 11501
  $listener = New-Object System.Net.Sockets.TcpListener([Net.IPAddress]::Loopback, 11501)
  $listener.Start()
  Log "port occupied"

  # 2) 写 start（此刻 runner 会反复尝试启动 strata，bind 失败 → 引擎自杀 → 团灭宿主 Job，
  #    但本脚本在计划任务身份下不受影响；观察者死亡反而会释放端口 —— 所以改为短观察）
  WB @{ action = 'start'; last_use = 0; model_key = 'qwen4-gsq-rco-uncensored-iq3xs' }
  Log "start written"

  # 观察 25s 内的尝试（bind-fail 引擎存活期约 30-60s，此窗口内端口仍被占）
  Start-Sleep 25
  $h = HB
  $res.obs_during_occupy = @{ hb_running = $h.running; strata = @(Get-Process strata -ErrorAction SilentlyContinue).Count }
  Log "during occupy: hb_running=$($h.running) strata=$($res.obs_during_occupy.strata)"
} catch { Log "EXC-A: $_"; $res.errA = "$_" }

# 3) 无论如何释放端口（若 listener 已随团灭消失则跳过）
try { if ($listener) { $listener.Stop(); Log "port released by observer" } } catch { Log "listener already gone (host-job kill): $_"; $res.listener_killed_with_job = $true }

# 4) 等恢复
try {
  $res.recovered = Wait-HB { param($h) $h.running -and $h.healthy } 420
  Log "recovered=$($res.recovered)"
} catch { Log "EXC-B: $_"; $res.errB = "$_" }

# 5) 重新占端口做「干净的无重试观察」：这次先占住，等 70s 让引擎彻底稳定在失败态再查残尸
try {
  WB @{ action = 'stopped'; last_use = 0 }
  [void](Wait-HB { param($h) -not $h.running } 120)
  Start-Sleep 8
  $listener2 = New-Object System.Net.Sockets.TcpListener([Net.IPAddress]::Loopback, 11501)
  $listener2.Start()
  WB @{ action = 'start'; last_use = 0; model_key = 'qwen4-gsq-rco-uncensored-iq3xs' }
  Log "second occupy: start written"
  Start-Sleep 70
  $h = HB
  $res.second_occupy = @{
    hb_running = $h.running
    hb_error_state_not_hung = ($null -ne $h.running -and -not $h.running)
    strata_orphans = @(Get-Process strata -ErrorAction SilentlyContinue).Count
    serve_orphans = @(Get-Process python -ErrorAction SilentlyContinue | Where-Object { $_.Id -ne (HB).watchdog_pid }).Count
  }
  Log "second occupy result: $($res.second_occupy | ConvertTo-Json -Compress)"
  $listener2.Stop()
  Log "port released"
} catch { Log "EXC-C: $_"; $res.errC = "$_" }

try { $res.recovered2 = Wait-HB { param($h) $h.running -and $h.healthy } 420; Log "recovered2=$($res.recovered2)" } catch { Log "EXC-D: $_" }
WB @{ action = 'stopped'; last_use = 0 }
$res | ConvertTo-Json -Depth 5 | Set-Content $OUT -Encoding UTF8
Log "WROTE $OUT === end ==="
