@echo off
cd /d "%~dp0"
if not exist .env (
  echo Falta el archivo .env: copia .env.example, llamalo .env y rellenalo.
  pause
  exit /b 1
)
py -m pip install -r requirements.txt
py bot.py
pause
