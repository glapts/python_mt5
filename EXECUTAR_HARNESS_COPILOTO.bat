@echo off
chcp 65001 >nul
title Assistente WIN - Execution Harness (Modo Copiloto - MT5)
cd /d "%~dp0"
set "PY=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"

echo ===============================================================================
echo     INICIANDO EXECUTION HARNESS - MODO COPILOTO / METATRADER 5 (WIN B3)
echo ===============================================================================
echo.
"%PY%" run_harness_copilot.py --mode COPILOT

pause
