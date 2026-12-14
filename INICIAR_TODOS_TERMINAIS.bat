@echo off
chcp 65001 >nul
title INICIAR TODOS OS TERMINAIS - PYTHON_MT5 (WIN B3)
cd /d "%~dp0"

echo ===============================================================================
echo     INICIALIZANDO OS 4 TERMINAIS OPERACIONAIS (WIN B3 - METATRADER 5)
echo ===============================================================================
echo.
echo 1. Orquestrador Multi-Agente (MT5)...
start "1. ORQUESTRADOR MULTI-AGENTE" cmd /k "EXECUTAR_ORQUESTRADOR_AGENTES.bat"
timeout /t 2 /nobreak > nul

echo 2. Execution Harness Copiloto (MT5)...
start "2. HARNESS COPILOTO" cmd /k "EXECUTAR_HARNESS_COPILOTO.bat"
timeout /t 2 /nobreak > nul

echo 3. Whale Flow Monitor (MT5 + Clipboard opcional)...
start "3. WHALE FLOW MONITOR" cmd /k "INICIAR_WHALE_NY_MONITOR.bat"
timeout /t 2 /nobreak > nul

echo 4. Scalper Glaucio SMC 1M (MT5)...
start "4. SCALPER GLAUCIO" cmd /k "INICIAR_SCALPER_GLAUCIO.bat"

echo.
echo ===============================================================================
echo     TODOS OS 4 TERMINAIS FORAM INICIALIZADOS COM SUCESSO!
echo ===============================================================================
pause
