$p = "$env:TEMP\s17-b3-holder.alive"
Set-Content $p "alive"
$l = New-Object System.Net.Sockets.TcpListener([Net.IPAddress]::Loopback, 11501)
$l.Start()
$end = (Get-Date).AddSeconds(600)
while ((Get-Date) -lt $end) { Set-Content $p ("alive " + (Get-Date -Format o)); Start-Sleep 2 }
$l.Stop()
