@echo off
title REPLAY SCALPER GLAUCIO - SMC 1 MINUTO WIN B3
chcp 65001 > nul
cd /d "%~dp0"
set "PY=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
echo ========================================================================
echo  EXECUTANDO REPLAY SCALPER GLAUCIO (HISTORICO WIN B3)
echo ========================================================================
"%PY%" run_scalper_glaucio.py --replay --date 2026-11-23
pause
