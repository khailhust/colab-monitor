param(
    [int]$Port = 8765,
    [double]$Interval = 3.0,
    [switch]$NoBrowser
)

$py = Join-Path $env:APPDATA "uv\tools\google-colab-cli\Scripts\python.exe"
if (-not (Test-Path $py)) {
    Write-Error "Khong tim thay Python cua google-colab-cli tai: $py"
    exit 1
}

$serverScript = Join-Path $PSScriptRoot "server.py"
if (-not $NoBrowser) {
    Start-Job -ScriptBlock {
        param($p)
        Start-Sleep -Seconds 2
        Start-Process "http://127.0.0.1:$p"
    } -ArgumentList $Port | Out-Null
}

Write-Host "Dang khoi dong Colab Resource Monitor tai http://127.0.0.1:$Port (Ctrl+C de dung)..." -ForegroundColor Cyan
& $py $serverScript --host 127.0.0.1 --port $Port --interval $Interval
