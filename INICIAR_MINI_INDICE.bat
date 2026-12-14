@echo off
chcp 65001 >nul
title Assistente Quantitativo B3 - Mini-Indice (WIN - MT5)
cd /d "%~dp0"
set "PY=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
"%PY%" main.py run-mt5 --symbol WIN
pause
