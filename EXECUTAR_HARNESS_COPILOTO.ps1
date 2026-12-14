# EXECUTAR_HARNESS_COPILOTO.ps1
$Host.UI.RawUI.WindowTitle = "Assistente WIN - Execution Harness (Modo Copiloto - MT5)"
Set-Location -Path $PSScriptRoot
$py = if (Test-Path "$PSScriptRoot\.venv\Scripts\python.exe") { "$PSScriptRoot\.venv\Scripts\python.exe" } else { "python" }

Write-Host "===============================================================================" -ForegroundColor Cyan
Write-Host "    INICIANDO EXECUTION HARNESS — MODO COPILOTO / METATRADER 5 (WIN B3)" -ForegroundColor Green
Write-Host "===============================================================================" -ForegroundColor Cyan
Write-Host ""

& $py run_harness_copilot.py --mode COPILOT
