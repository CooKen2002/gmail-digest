@echo off
cd /d %~dp0
call .venv\Scripts\activate.bat
gmail-digest run --apply >> logs\task.log 2>&1
