@echo off
chcp 65001 >nul
title Whale Flow US & NY Cash Open Monitor (WIN B3 - MT5)
cd /d "%~dp0"
set "PY=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"

echo ===============================================================================
echo     INICIANDO MONITOR INSTITUCIONAL & ABERTURA B3/NY (WIN B3 - MT5)
echo ===============================================================================
echo.
echo Abertura B3 alimentada via MetaTrader 5.
echo Opcional: copie ordens via Clipboard (Ctrl+C) para atribuicao de corretoras.
echo.
"%PY%" whale_ny_monitor.py --mode LIVE_CLIPBOARD --no-f8

pause
