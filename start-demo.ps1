$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) { throw 'Установите Python 3.10+ и выполните python -m pip install -r requirements.txt' }
& $python.Source public_server.py
