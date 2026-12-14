@echo off
title SCALPER GLAUCIO - SMC 1 MINUTO WIN B3 (MT5)
chcp 65001 > nul
cd /d "%~dp0"
set "PY=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
echo ========================================================================
echo  INICIANDO SCALPER GLAUCIO (SMC 1 MINUTO - METATRADER 5)
echo ========================================================================
"%PY%" -u run_scalper_glaucio.py --live
pause
