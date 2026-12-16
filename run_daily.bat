@echo off
rem Daily gmail-digest run. Flip FLAGS to "--apply" once digests look right.
set "FLAGS="

cd /d "%~dp0"
if not exist logs mkdir logs
echo ===== %date% %time% flags=[%FLAGS%] ===== >> logs\task.log
".venv\Scripts\gmail-digest.exe" run %FLAGS% >> logs\task.log 2>&1
set "RC=%ERRORLEVEL%"
echo exit code %RC% >> logs\task.log

if "%RC%"=="2" msg %USERNAME% "gmail-digest: Google login expired. Run: gmail-digest auth"
exit /b %RC%
