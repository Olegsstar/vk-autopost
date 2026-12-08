@echo off
chcp 65001 >nul
cd /d "%~dp0"
python autopost.py %*
if errorlevel 2 pause
