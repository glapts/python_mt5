# INICIAR_SCALPER_GLAUCIO.ps1
$Host.UI.RawUI.WindowTitle = "Scalper Glaucio - SMC 1 Minuto WIN B3 (MT5)"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = "utf-8"

Set-Location -Path $PSScriptRoot
$py = if (Test-Path "$PSScriptRoot\.venv\Scripts\python.exe") { "$PSScriptRoot\.venv\Scripts\python.exe" } else { "python" }

Write-Host "========================================================================" -ForegroundColor Cyan
Write-Host " INICIANDO SCALPER GLAUCIO (SMC 1 MINUTO - METATRADER 5)                " -ForegroundColor Green
Write-Host "========================================================================" -ForegroundColor Cyan
Write-Host ""

& $py -u run_scalper_glaucio.py --live
