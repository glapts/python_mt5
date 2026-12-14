# Assistente Quantitativo B3 - Vale S.A. (VALE3 - MT5)
$host.UI.RawUI.WindowTitle = "Assistente Quantitativo B3 - Vale S.A. (VALE3 - MT5)"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Set-Location -Path $PSScriptRoot
$py = if (Test-Path "$PSScriptRoot\.venv\Scripts\python.exe") { "$PSScriptRoot\.venv\Scripts\python.exe" } else { "python" }
& $py main.py run-mt5 --symbol VALE3
