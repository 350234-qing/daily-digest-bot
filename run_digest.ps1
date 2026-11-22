# Codex Daily Digest runner (called by Task Scheduler DailyAIDigest, or run manually)
$ErrorActionPreference = "Continue"
$base = "D:\我的项目\03-每日周报"
$py = "D:\自己下载\Python312\python.exe"
if (-not (Test-Path $py)) { $py = "python" }
Set-Location $base
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"
& $py "$base\daily_digest.py" --config "$base\config.json"
exit $LASTEXITCODE
