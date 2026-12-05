$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot
$Db = Join-Path $ProjectRoot 'database\normalized\mpsc_student_ready_22965.db'
if (-not (Test-Path $Db)) { throw "Final MPSC database missing: $Db" }
if (-not (Test-Path (Join-Path $PSScriptRoot '.env'))) { throw 'Create telegram_bot\.env from telegram_bot\.env.example and set MPSC_TELEGRAM_BOT_TOKEN.' }
python -m pip install -r telegram_bot\requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
python telegram_bot\bot.py
if ($LASTEXITCODE -ne 0) { throw 'Telegram bot exited with an error.' }
