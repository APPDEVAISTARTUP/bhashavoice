@echo off
REM BhashaVoice - double-click to run locally on Windows
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONUTF8=1
where python >nul 2>nul || (echo Python is not installed. Get it from https://www.python.org/downloads/ and tick "Add Python to PATH". & pause & exit /b 1)
if not exist .env (echo SARVAM_API_KEY=> .env & echo Add your Sarvam API key to the .env file, then run this again. & notepad .env & exit /b 1)
python -m pip install --quiet --disable-pip-version-check -r requirements.txt
start "" http://localhost:8000
python server.py
pause
