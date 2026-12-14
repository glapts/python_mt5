@echo off
chcp 65001 >nul
title PYTHON_MT5 - PAPER LIVE SCALPER GLAUCIO (C_S1h_TT_CB3 | ZERO ORDEM REAL)
cd /d "%~dp0"
set "PY=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"

echo ===============================================================================
echo   SIMULADOR PAPER_LIVE — SCALPER GLAUCIO (PERFIL C_S1h_TT_CB3)
echo   - Consome Bid/Ask e ticks reais do MT5 conectado (ex.: BancoBTGPactual-PRD)
echo   - NUNCA chama mt5.order_send() — mantenha "Algo Trading" DESLIGADO (vermelho)
echo   - Fill: TRADE_THROUGH | Custo B3: 2.5 pts/trade | Max. stops/dia: 3
echo   - Saida: data\paper_trades_mt5.csv e data\execucoes_mt5.csv
echo ===============================================================================
echo.
"%PY%" -u run_auto_demo_mt5.py --mode PAPER_LIVE --symbol WIN --contracts 1 --max-stops 3 --be-trigger 0 --be-offset 0 --expiry-min 15 --max-spread 10 --paper-fill-mode TRADE_THROUGH --paper-cost-pts 2.5 --paper-check-mode ADVISORY

pause
