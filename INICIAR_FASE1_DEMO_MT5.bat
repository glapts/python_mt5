@echo off
chcp 65001 >nul
title PYTHON_MT5 - FASE 1 VWAP/SMC + PROFIT RTD SHADOW (TRAVA FISICA DEMO_ONLY)
set "PROJECT_DIR=C:\Users\glaci\OneDrive\Documentos\Python_MT5"
cd /d "%PROJECT_DIR%"
set "PY=python"
if exist "%PROJECT_DIR%\.venv\Scripts\python.exe" set "PY=%PROJECT_DIR%\.venv\Scripts\python.exe"

echo ===============================================================================
echo   PYTHON_MT5 — FASE 1: VWAP/SMC + SHADOW LIMIT 2M + PROFIT RTD SHADOW
echo   - Trava Fisica : DEMO_ONLY (bloqueia na hora se detectar conta REAL/PRD)
echo   - Payoff       : Alvo +175 pts / Stop tecnico 60-150 pts (Buffer +20 pts)
echo   - Janela DEMO  : 09:03-17:00 BRT (sem desligamento precoce / zeragem 17:55)
echo   - Profit RTD   : MODO SOMBRA (VETO=False / EXTENDER=False)
echo   - Telemetria   : data\fase1_vwap_smc_sinais.csv e .jsonl
echo ===============================================================================
echo.
"%PY%" -u run_auto_demo_mt5.py --mode DEMO_ONLY --symbol WIN --contracts 1 --fase1 --rtd-shadow

echo.
echo [FASE 1 ENCERRADA] Para gerar o relatorio pos-pregao, execute:
echo   "%PY%" scripts\relatorio_fase1_pos_pregao.py --input data\fase1_vwap_smc_sinais.csv
echo.
pause
