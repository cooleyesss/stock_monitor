@echo off
setlocal enabledelayedexpansion
set PORT=8777
set FOUND=0

rem Kill the process listening on port 8777 (dashboard server)
for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":%PORT%" ^| findstr "LISTENING"') do (
  if not "%%p"=="0" (
    echo [INFO] Killing PID %%p ...
    taskkill /PID %%p /F >nul 2>&1
    set FOUND=1
  )
)

if "!FOUND!"=="1" (
  echo [OK] Dashboard stopped.
) else (
  echo [INFO] No process listening on port %PORT%.
)
ping -n 3 127.0.0.1 >nul
exit /b 0
