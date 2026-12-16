@echo off
setlocal
cd /d "%~dp0"
set PORT=8777

netstat -ano | findstr ":%PORT%" | findstr "LISTENING" >nul
if not errorlevel 1 (
  echo [INFO] Port %PORT% is already listening, dashboard seems running.
  start "" http://127.0.0.1:%PORT%/
  ping -n 3 127.0.0.1 >nul
  exit /b 0
)

echo [INFO] Dashboard: http://127.0.0.1:%PORT%/
echo [INFO] Close this window or press Ctrl+C to stop.

rem open browser after the server is up (runs detached, does not block)
start "" /b cmd /c "ping -n 4 127.0.0.1 >nul & start http://127.0.0.1:%PORT%/"

python -u dashboard_server.py --port %PORT%

echo [INFO] Dashboard stopped.
pause
