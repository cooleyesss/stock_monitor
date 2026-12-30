# start_dash.ps1 - persistent web services for stock_monitor:
#   dashboard_server.py -> http://127.0.0.1:8777  (main board)
#   holdings_editor.py  -> http://127.0.0.1:8766  (holdings editor / watch)
# Created 2026-12-29: registered as the StockMonitor_Dash logon scheduled task,
# so the web board survives TRAE session/sandbox reclamation and machine reboot.
# Mechanism mirrors start.ps1: data\pids\<name>.pid = PID|startTime;
# alive check = process exists + name is python + startTime matches (PID-reuse guard).
$env:PYTHONIOENCODING = 'utf-8'
$root = 'D:\trae_projects\stock_monitor'
$pidDir = Join-Path $root 'data\pids'
New-Item -ItemType Directory -Force -Path $pidDir | Out-Null

function Get-AliveProc([string]$pidFile) {
    if (-not (Test-Path $pidFile)) { return $null }
    $parts = (Get-Content $pidFile -Raw).Trim() -split '\|'
    if ($parts.Count -lt 2) { return $null }
    $proc = Get-Process -Id $parts[0] -ErrorAction SilentlyContinue
    if (-not $proc -or $proc.ProcessName -ne 'python') { return $null }
    try {
        if ($proc.StartTime.ToString('yyyy-MM-dd HH:mm:ss') -ne $parts[1]) { return $null }
    } catch { return $null }
    return $proc
}

# Adopt a python process already LISTENING on the port (e.g. started manually in a window),
# so the logon task never double-starts a web server (bind would fail anyway).
function Find-PortProc([int]$port) {
    $line = netstat -ano | Select-String 'LISTENING' | Select-String ":$port\s" | Select-Object -First 1
    if (-not $line) { return $null }
    $cols = ($line.ToString().Trim() -split '\s+')
    $opid = $cols[-1]
    $proc = Get-Process -Id $opid -ErrorAction SilentlyContinue
    if ($proc -and $proc.ProcessName -eq 'python') { return $proc }
    return $null
}

function Ensure-Service([string]$Name, [string]$PidFile, [int]$Port, [string[]]$ArgList, [string]$OutLog, [string]$ErrLog) {
    $alive = Get-AliveProc $PidFile
    if ($alive) {
        Write-Host "[$Name] already running (PID $($alive.Id))"
        return
    }
    $portProc = Find-PortProc $Port
    if ($portProc) {
        "$($portProc.Id)|$($portProc.StartTime.ToString('yyyy-MM-dd HH:mm:ss'))" | Out-File -FilePath $PidFile -Encoding ascii
        Write-Host "[$Name] adopted existing listener on port $Port (PID $($portProc.Id))"
        return
    }
    $p = Start-Process python -ArgumentList $ArgList -WorkingDirectory $root `
        -RedirectStandardOutput $OutLog -RedirectStandardError $ErrLog `
        -WindowStyle Hidden -PassThru
    Start-Sleep -Seconds 2
    if ($p -and -not $p.HasExited) {
        "$($p.Id)|$($p.StartTime.ToString('yyyy-MM-dd HH:mm:ss'))" | Out-File -FilePath $PidFile -Encoding ascii
        Write-Host "[$Name] started OK (PID $($p.Id), port $Port)"
    } else {
        Write-Host "[$Name] start FAILED, check $ErrLog" -ForegroundColor Red
    }
}

Ensure-Service 'dashboard' (Join-Path $pidDir 'dash_svr.pid') 8777 `
    @('-u', 'dashboard_server.py', '--port', '8777') `
    (Join-Path $root 'dashboard.log') (Join-Path $root 'dashboard_err.log')

Ensure-Service 'holdings_editor' (Join-Path $pidDir 'holdings_editor.pid') 8766 `
    @('-u', 'holdings_editor.py', '--port', '8766') `
    (Join-Path $root 'holdings_editor.log') (Join-Path $root 'holdings_editor_err.log')
