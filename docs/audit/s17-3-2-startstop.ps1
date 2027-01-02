# §17.3.2 实机验收：连续 10 次 start / 10 次 stop（V2 守夜人 pid 见 heartbeat）
# 每轮：写 request.json stop → 等 heartbeat running=false（含 server_pid 清零）
#       → 写 request.json start → 等 heartbeat healthy=true
# 每轮记录 stop_sec / start_sec / 残留进程检查（strata* 与 serve 唯一性）
$ErrorActionPreference = 'Continue'
$rt = 'C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot\runtime'
$req = Join-Path $rt 'request.json'
$hb  = Join-Path $rt 'heartbeat.json'
$results = @()
function Read-HB { try { Get-Content $hb -Raw | ConvertFrom-Json } catch { $null } }
function Write-Req($action) {
  # UTF-8 无 BOM（PS 5.1 Set-Content utf8 会带 BOM；runner 已容错但仍按规范写）
  $json = @{ action = $action; last_use = 0 } | ConvertTo-Json -Compress
  [IO.File]::WriteAllText($req, $json, (New-Object System.Text.UTF8Encoding($false)))
}
for ($i = 1; $i -le 10; $i++) {
  # ---- stop ----
  Write-Req 'stop'
  $t0 = Get-Date; $stopped = $false
  while (((Get-Date) - $t0).TotalSeconds -lt 240) {
    Start-Sleep -Seconds 2
    $h = Read-HB
    if ($h -and -not $h.running -and -not $h.server_pid) { $stopped = $true; break }
  }
  $stopSec = [math]::Round(((Get-Date) - $t0).TotalSeconds, 1)
  $leftover = @(Get-Process -Name 'strata','strata-vision','serve' -ErrorAction SilentlyContinue)
  # ---- start ----
  Write-Req 'start'
  $t1 = Get-Date; $started = $false
  while (((Get-Date) - $t1).TotalSeconds -lt 420) {
    Start-Sleep -Seconds 2
    $h = Read-HB
    if ($h -and $h.running -and $h.healthy) { $started = $true; break }
  }
  $startSec = [math]::Round(((Get-Date) - $t1).TotalSeconds, 1)
  $up = @(Get-Process -Name 'strata','strata-vision','serve' -ErrorAction SilentlyContinue)
  $row = [ordered]@{
    cycle = $i; stop_sec = $stopSec; stopped = $stopped
    leftover_after_stop = ($leftover | ForEach-Object { "$($_.ProcessName):$($_.Id)" }) -join ','
    start_sec = $startSec; started = $started
    procs_when_up = ($up | ForEach-Object { "$($_.ProcessName):$($_.Id)" }) -join ','
    server_pid = if ($h) { $h.server_pid } else { $null }
  }
  $results += New-Object PSObject -Property $row
  $row | ConvertTo-Json -Compress
}
$results | ConvertTo-Json -Depth 3 | Set-Content 'C:\Users\Administrator\Documents\deepseek-harness\default-workspace\dsh-strata-watchdog\docs\audit\s17-3-2-startstop-results.json' -Encoding utf8
"DONE cycles=$($results.Count)"
