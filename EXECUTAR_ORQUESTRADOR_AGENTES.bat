@echo off
chcp 65001 >nul
title Comite Multi-Agente e Orquestrador (WIN B3 - MT5)
cd /d "%~dp0"
set "PY=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"

echo ===============================================================================
echo     INICIANDO COMITE MULTI-AGENTE E ORQUESTRADOR DE MESA (WIN B3 - MT5)
echo ===============================================================================
echo.
"%PY%" run_orchestrator.py --interval 10 --mode COPILOT

pause
