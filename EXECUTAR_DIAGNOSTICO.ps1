# Diagnóstico do Sistema - MetaTrader 5 & B3
$host.UI.RawUI.WindowTitle = "Diagnóstico do Sistema - MetaTrader 5 & B3"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Set-Location -Path $PSScriptRoot
$py = if (Test-Path "$PSScriptRoot\.venv\Scripts\python.exe") { "$PSScriptRoot\.venv\Scripts\python.exe" } else { "python" }
& $py main.py diagnose
