# Chạy bot Telegram kết nối LM Studio trên Windows Server.
# Dùng sau khi đã tạo venv và cài requirements.txt.

Set-Location $PSScriptRoot

$Python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    Write-Error "Không thấy $Python. Hãy chạy: py -m venv .venv; .\.venv\Scripts\pip install -r requirements.txt"
    exit 1
}

& $Python .\bot.py
