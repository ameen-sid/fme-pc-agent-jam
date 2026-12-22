@echo off
setlocal
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Please run as Administrator.
    pause
    exit /b 1
)

set "SERVICE_NAME=JAM_25_Agent"
set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
set "PYTHON_EXE=%APP_DIR%\venv\Scripts\python.exe"

if not exist "%PYTHON_EXE%" (
    echo Creating venv...
    python -m venv "%APP_DIR%\venv"
)

if not exist "%APP_DIR%\logs" mkdir "%APP_DIR%\logs"

nssm stop %SERVICE_NAME% >nul 2>&1
nssm remove %SERVICE_NAME% confirm >nul 2>&1

nssm install %SERVICE_NAME% "%PYTHON_EXE%" "-u" "%APP_DIR%\machine_status_agent.py"
nssm set %SERVICE_NAME% AppDirectory "%APP_DIR%"
nssm set %SERVICE_NAME% Start SERVICE_AUTO_START
nssm set %SERVICE_NAME% AppStdout "%APP_DIR%\logs\service_stdout.log"
nssm set %SERVICE_NAME% AppStderr "%APP_DIR%\logs\service_stderr.log"
nssm set %SERVICE_NAME% AppRotateFiles 1
nssm set %SERVICE_NAME% AppRotateOnline 1
nssm set %SERVICE_NAME% AppRotateBytes 5242880
nssm set %SERVICE_NAME% AppExit Default Restart
nssm set %SERVICE_NAME% AppRestartDelay 5000
nssm set %SERVICE_NAME% AppStopMethodConsole 10000

sc failure %SERVICE_NAME% reset= 86400 actions= restart/5000/restart/10000/restart/30000

nssm start %SERVICE_NAME%
nssm status %SERVICE_NAME%
pause
