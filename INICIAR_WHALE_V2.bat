@echo off
chcp 65001 >nul
title Whale Flow V2 - MetaTrader 5 Continuo + Clipboard/CSV (WIN B3)
cd /d "%~dp0"
set "PY=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"

echo ===============================================================================
echo    INICIANDO WHALE FLOW V2 (METATRADER 5 CONTINUO + CLIPBOARD/CSV OPCIONAL)
echo ===============================================================================
echo.
echo Nota: a API do MT5 nao fornece nome de corretora na B3; o radar continuo e o
echo cross-market rodam via MT5 e o Clipboard/CSV manual segue suportado para TIER 1.
echo.
"%PY%" whale_ny_monitor_v2.py --no-f8

pause
