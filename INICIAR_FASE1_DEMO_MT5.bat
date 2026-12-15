@echo off
chcp 65001 >nul
title PYTHON_MT5 - FASE 2A (H41) VWAP/SMC + PROFIT SALDO OCR SHADOW (DEMO_ONLY)
set "PROJECT_DIR=C:\Users\glaci\OneDrive\Documentos\Python_MT5"
cd /d "%PROJECT_DIR%"
set "PY=python"
if exist "%PROJECT_DIR%\.venv\Scripts\python.exe" set "PY=%PROJECT_DIR%\.venv\Scripts\python.exe"

echo ===============================================================================
echo   PYTHON_MT5 - FASE 2A (H41): VWAP/SMC ESTRUTURAL + PROFIT SALDO OCR SHADOW
echo   - Trava Fisica : DEMO_ONLY (bloqueia na hora se detectar conta REAL/PRD)
echo   - Perfil H41   : TEND<=350 pts / SEM FVG_60M / VWAP_SUST>=10m
echo   - Payoff       : Alvo +250 pts / Stop tecnico 60-150 pts (Buffer +20 pts)
echo   - Janela DEMO  : 10:00-17:00 BRT (zeragem compulsoria 17:55) / 5 contratos
echo   - Profit Shadow: SALDO_OCR + RTD (MODO SOMBRA: VETO=False / EXTENDER=False)
echo   - Telemetria   : data\fase2a_h41_sinais.csv e .jsonl
echo ===============================================================================
echo.
"%PY%" -u run_auto_demo_mt5.py --mode DEMO_ONLY --symbol WIN --contracts 5 --fase2a --rtd-shadow

echo.
echo [FASE 2A ENCERRADA] Para gerar o relatorio pos-pregao, execute:
echo   "%PY%" scripts\relatorio_fase1_pos_pregao.py --input data\fase2a_h41_sinais.csv
echo.
pause
