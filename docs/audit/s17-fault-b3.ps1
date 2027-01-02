# §17.5.2 端口占用 终版观察（WMI 脱离宿主 Job 运行）
# 机制认知：runner.launch() 前置 reap_orphans()（runner.py:407-430）会把 netstat 上
# 占内部端口的进程及其子树 taskkill /T /F（V1 :364「清理上一任遗留」语义）。
# 因此观察者本身持端口必被杀（b/b2 已两次实证）；本版改由子进程持端口。
$ErrorActionPreference = 'Continue'
$RT   = 'C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot\runtime'
$DIR  = 'C:\Users\Administrator\Documents\deepseek-harness\default-workspace\dsh-strata-watchdog\docs\audit'
$OUT  = "$DIR\s17-fault-b3-results.json"
$log  = "$DIR\s17-fault-b3-trace.log"
function Log($m) { Add-Content $log ("[{0}] {1}" -f (Get-Date -Format 'HH:mm:ss.fff'), $m) }
function WB($o)  { [IO.File]::WriteAllText("$RT\request.json", ($o | ConvertTo-Json -Compress), (New-Object System.Text.UTF8Encoding($false))) }
function HB { try { Get-Content "$RT\heartbeat.json" -Raw | ConvertFrom-Json } catch { $null } }
function Wait-HB($cond, $sec) {
  $t0 = Get-Date
  while (((Get-Date) - $t0).TotalSeconds -lt $sec) {
    Start-Sleep 4
    $h = HB
    if ($h -and (& $cond $h)) { return $true }
  }
  return $false
}
Log "=== b3 start (pid=$PID) ==="
$res = [ordered]@{ started = (Get-Date -Format o) }

# 0) 停稳
WB @{ action = 'stopped'; last_use = 0 }
$res.stopped = Wait-HB { param($h) -not $h.running } 120
Start-Sleep 8
Log "stopped=$($res.stopped)"

# 1) 派生子进程持端口（写 marker 文件证明存活；被 reap 击杀后 marker 停更）
$holderPidFile = "$DIR\s17-fault-b3-holder.pid"
$holderScript  = "$DIR\s17-fault-b3-holder.ps1"
@'
$p = "$env:TEMP\s17-b3-holder.alive"
Set-Content $p "alive"
$l = New-Object System.Net.Sockets.TcpListener([Net.IPAddress]::Loopback, 11501)
$l.Start()
$end = (Get-Date).AddSeconds(600)
while ((Get-Date) -lt $end) { Set-Content $p ("alive " + (Get-Date -Format o)); Start-Sleep 2 }
$l.Stop()
'@ | Set-Content $holderScript -Encoding UTF8
Remove-Item "$env:TEMP\s17-b3-holder.alive" -ErrorAction SilentlyContinue
$holder = Start-Process powershell -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$holderScript`"" -WindowStyle Hidden -PassThru
$holder.Id | Set-Content $holderPidFile
Start-Sleep 4
$res.holder_pid = $holder.Id
$res.holder_listening = (Test-Path "$env:TEMP\s17-b3-holder.alive")
Log "holder pid=$($holder.Id) listening=$($res.holder_listening)"

# 2) 写 start（runner 会 reap 杀掉 holder 树 → 起引擎）
WB @{ action = 'start'; last_use = 0; model_key = 'qwen4-gsq-rco-uncensored-iq3xs' }
Log "start written; waiting holder death"
$t0 = Get-Date
while (((Get-Date) - $t0).TotalSeconds -lt 90) {
  Start-Sleep 3
  if ($holder.HasExited) { break }
}
$res.holder_killed = $holder.HasExited
$res.holder_exit_code = if ($holder.HasExited) { $holder.ExitCode } else { $null }
Log "holder killed=$($res.holder_killed) exit=$($res.holder_exit_code)"

# 3) 等引擎恢复
$res.recovered = Wait-HB { param($h) $h.running -and $h.healthy } 420
Log "recovered=$($res.recovered)"
Start-Sleep 10
$h = HB
$py = Get-Process python -ErrorAction SilentlyContinue | Where-Object { $_.Id -ne $h.watchdog_pid }
$str = Get-Process strata -ErrorAction SilentlyContinue
$res.after_recovery = @{
  hb_running = $h.running; hb_healthy = $h.healthy; server_pid = $h.server_pid
  strata_count = @($str).Count
  stray_python = @($py | Where-Object { $_.Id -ne $h.server_pid }).Count
}
Log "after_recovery: $($res.after_recovery | ConvertTo-Json -Compress)"

# 4) 收尾停机（恢复待命态）
WB @{ action = 'stopped'; last_use = 0 }
$res.stopped_again = Wait-HB { param($h) -not $h.running } 120
Log "stopped_again=$($res.stopped_again)"
$res.finished = (Get-Date -Format o)
$res | ConvertTo-Json -Depth 5 | Set-Content $OUT -Encoding UTF8
Log "WROTE $OUT === end ==="
