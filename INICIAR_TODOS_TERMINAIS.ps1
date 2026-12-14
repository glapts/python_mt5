# INICIAR_TODOS_TERMINAIS.ps1
# Inicializa os 4 módulos operacionais do Python_MT5 (WIN B3 - MetaTrader 5)
$Host.UI.RawUI.WindowTitle = "Inicializador Geral - Python_MT5 (WIN B3)"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = "utf-8"

$root = $PSScriptRoot
Set-Location -Path $root
$py = if (Test-Path "$root\.venv\Scripts\python.exe") { "$root\.venv\Scripts\python.exe" } else { "python" }

Write-Host "===============================================================================" -ForegroundColor Cyan
Write-Host "    INICIALIZANDO OS 4 TERMINAIS OPERACIONAIS (WIN B3 - METATRADER 5)          " -ForegroundColor Green
Write-Host "===============================================================================" -ForegroundColor Cyan
Write-Host ""

# 1. Orquestrador Multi-Agente
Write-Host "[1/4] Iniciando Orquestrador Multi-Agente (MT5)..." -ForegroundColor Yellow
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$root'; `$Host.UI.RawUI.WindowTitle='1. ORQUESTRADOR MULTI-AGENTE'; `$env:PYTHONIOENCODING='utf-8'; & '$py' run_orchestrator.py --interval 10 --mode COPILOT"
Start-Sleep -Seconds 2

# 2. Execution Harness Copiloto
Write-Host "[2/4] Iniciando Execution Harness Copiloto (MT5)..." -ForegroundColor Yellow
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$root'; `$Host.UI.RawUI.WindowTitle='2. HARNESS COPILOTO'; `$env:PYTHONIOENCODING='utf-8'; & '$py' run_harness_copilot.py --symbol WIN --mode COPILOT"
Start-Sleep -Seconds 2

# 3. Whale Flow Monitor
Write-Host "[3/4] Iniciando Whale Flow Monitor (MT5 + Clipboard opcional)..." -ForegroundColor Yellow
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$root'; `$Host.UI.RawUI.WindowTitle='3. WHALE FLOW MONITOR'; `$env:PYTHONIOENCODING='utf-8'; & '$py' whale_ny_monitor.py --mode LIVE_CLIPBOARD --no-f8"
Start-Sleep -Seconds 2

# 4. Scalper Glaucio SMC 1M
Write-Host "[4/4] Iniciando Scalper Glaucio SMC 1M (MT5)..." -ForegroundColor Yellow
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$root'; `$Host.UI.RawUI.WindowTitle='4. SCALPER GLAUCIO'; `$env:PYTHONIOENCODING='utf-8'; & '$py' -u run_scalper_glaucio.py --live"

Write-Host ""
Write-Host "===============================================================================" -ForegroundColor Cyan
Write-Host "    TODOS OS 4 TERMINAIS FORAM INICIALIZADOS COM SUCESSO!                      " -ForegroundColor Green
Write-Host "===============================================================================" -ForegroundColor Cyan
Write-Host "Dica: Para encerrar qualquer módulo, pressione Ctrl+C na janela correspondente." -ForegroundColor Gray
