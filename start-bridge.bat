@echo off
rem Starts the normal-WhatsApp bridge on Windows (reads WA_PHONE from .env). Run "npm install" in bridge\ once first.
cd /d "%~dp0"
for /f "usebackq tokens=1,* delims==" %%a in (".env") do if /i "%%a"=="WA_PHONE" set "WA_PHONE=%%b"
cd bridge
node nearmind-bridge.js
pause
