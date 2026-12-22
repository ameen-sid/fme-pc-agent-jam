@echo off
set "SERVICE_NAME=JAM_25_Agent"
nssm status %SERVICE_NAME%
sc query %SERVICE_NAME%
pause
