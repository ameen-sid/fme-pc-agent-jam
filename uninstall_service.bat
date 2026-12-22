@echo off
setlocal
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Please run as Administrator.
    pause
    exit /b 1
)

set "SERVICE_NAME=JAM_25_Agent"
nssm stop %SERVICE_NAME%
nssm remove %SERVICE_NAME% confirm
pause
