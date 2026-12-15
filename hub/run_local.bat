@echo off
rem Локальный запуск витрины: http://127.0.0.1:8090/ (как play.proaibro.ru, но на этом ПК)
cd /d "%~dp0.."
if exist "C:\Program Files\Git\bin\bash.exe" (
  "C:\Program Files\Git\bin\bash.exe" hub/run_local.sh
) else (
  bash hub/run_local.sh
)
pause
