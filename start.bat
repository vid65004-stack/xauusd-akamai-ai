@echo off
cd /d "%~dp0"
title AKAMAI AI SIGNAL - 12 Pairs + 6-AI + Telegram
echo ===================================================
echo   Starting AKAMAI AI SIGNAL (12 Pairs + 6-AI)...
echo   Open: http://127.0.0.1:5000
echo ===================================================
python cloud_entry.py
if errorlevel 1 pause
