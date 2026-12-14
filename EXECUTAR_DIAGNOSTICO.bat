@echo off
chcp 65001 >nul
title Diagnostico do Sistema - MetaTrader 5 & B3
cd /d "%~dp0"
set "PY=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
"%PY%" main.py diagnose
pause
