@echo off
chcp 65001 > nul
cls
echo ======================================================================
echo   BACKTEST COM DADOS HISTORICOS REAIS B3
echo   Algoritmo SMC ^& Tape Reading Institucional (Python_MT5)
echo ======================================================================
echo.

cd /d "%~dp0"
set "PY=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"

echo 1. Verificando arquivos CSV na pasta data\historico...
"%PY%" check_real_data.py
echo.

set /p RESP="Deseja iniciar o processamento completo agora? (S/N): "
if /i "%RESP%"=="S" (
    echo.
    echo Iniciando Replay e Auditoria Quantitativa...
    "%PY%" batch_backtest.py --dir "%~dp0data\historico" --mode FIXO
) else (
    echo Operacao cancelada.
)

pause
