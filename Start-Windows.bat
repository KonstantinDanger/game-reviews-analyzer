@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Аналізатор відгуків Steam
where python >nul 2>nul
if %errorlevel%==0 (
  python app.py
  goto end
)
where py >nul 2>nul
if %errorlevel%==0 (
  py app.py
  goto end
)
echo Python не знайдено. Встановіть його з python.org (поставте галочку "Add Python to PATH") і запустіть цей файл ще раз.
:end
pause
