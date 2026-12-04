@echo off
chcp 65001 > nul
echo ========================================================
echo   HERMES RENTAL MONITOR - Web Dashboard (127.0.0.1:8501)
echo ========================================================
cd /d "%~dp0"
.venv\Scripts\streamlit.exe run src\web_dashboard.py --server.address 127.0.0.1 --server.port 8501
pause
