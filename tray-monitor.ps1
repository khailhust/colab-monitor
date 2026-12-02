param(
    [int]$Port = 8765,
    [double]$Interval = 2.0
)

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$py = Join-Path $env:APPDATA "uv\tools\google-colab-cli\Scripts\python.exe"
if (-not (Test-Path $py)) {
    [System.Windows.Forms.MessageBox]::Show("Khong tim thay Python cua google-colab-cli tai: $py", "Colab Monitor")
    exit 1
}

$serverScript = Join-Path $PSScriptRoot "server.py"
$baseUrl = "http://127.0.0.1:$Port"
$script:serverProc = $null

function Test-ServerAlive {
    try {
        $resp = Invoke-WebRequest -Uri "$baseUrl/api/snapshot" -UseBasicParsing -TimeoutSec 2
        return ($resp.StatusCode -eq 200)
    } catch {
        return $false
    }
}

if (-not (Test-ServerAlive)) {
    $argList = "`"$serverScript`" --host 127.0.0.1 --port $Port --interval $Interval"
    $script:serverProc = Start-Process -FilePath $py -ArgumentList $argList -WindowStyle Hidden -PassThru
    Start-Sleep -Seconds 2
}

Add-Type @"
using System;
using System.Runtime.InteropServices;
public class TrayIconHelper {
    [DllImport("user32.dll", SetLastError = true)]
    public static extern bool DestroyIcon(IntPtr hIcon);
}
"@

function New-StatusIcon([System.Drawing.Color]$dotColor) {
    $bmp = New-Object System.Drawing.Bitmap 32, 32
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $g.Clear([System.Drawing.Color]::Transparent)

    $bgBrush = New-Object System.Drawing.SolidBrush ([System.Drawing.Color]::FromArgb(255, 17, 24, 39))
    $g.FillEllipse($bgBrush, 1, 1, 30, 30)

    $ringPen = New-Object System.Drawing.Pen ([System.Drawing.Color]::FromArgb(255, 56, 72, 102)), 2
    $g.DrawEllipse($ringPen, 2, 2, 28, 28)

    $dotBrush = New-Object System.Drawing.SolidBrush $dotColor
    $g.FillEllipse($dotBrush, 8, 8, 16, 16)

    $hIcon = $bmp.GetHicon()
    $icon = [System.Drawing.Icon]::FromHandle($hIcon).Clone()
    [TrayIconHelper]::DestroyIcon($hIcon) | Out-Null
    $dotBrush.Dispose(); $ringPen.Dispose(); $bgBrush.Dispose(); $g.Dispose(); $bmp.Dispose()
    return $icon
}

$icons = @{
    ok      = New-StatusIcon ([System.Drawing.Color]::FromArgb(255, 52, 211, 153))
    warn    = New-StatusIcon ([System.Drawing.Color]::FromArgb(255, 245, 158, 11))
    danger  = New-StatusIcon ([System.Drawing.Color]::FromArgb(255, 239, 68, 68))
    idle    = New-StatusIcon ([System.Drawing.Color]::FromArgb(255, 100, 116, 139))
}

$notify = New-Object System.Windows.Forms.NotifyIcon
$notify.Icon = $icons.idle
$notify.Text = "Colab Resource Monitor"
$notify.Visible = $true

$menu = New-Object System.Windows.Forms.ContextMenuStrip
$infoItem = $menu.Items.Add("Dang ket noi...")
$infoItem.Enabled = $false
$menu.Items.Add("-") | Out-Null
$openItem = $menu.Items.Add("Mo Dashboard (Browser)")
$balloonItem = $menu.Items.Add("Canh bao Windows Balloon: Bat")
$balloonItem.Checked = $true
$menu.Items.Add("-") | Out-Null
$exitItem = $menu.Items.Add("Thoat (Dung ca Server)")
$notify.ContextMenuStrip = $menu

$script:balloonEnabled = $true
$script:lastAlertTime = [datetime]::MinValue

$openItem.Add_Click({ Start-Process $baseUrl })
$notify.Add_DoubleClick({ Start-Process $baseUrl })
$balloonItem.Add_Click({
    $script:balloonEnabled = -not $script:balloonEnabled
    $balloonItem.Checked = $script:balloonEnabled
    $balloonItem.Text = if ($script:balloonEnabled) { "Canh bao Windows Balloon: Bat" } else { "Canh bao Windows Balloon: Tat" }
})

$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 5000

$updateAction = {
    try {
        $resp = Invoke-WebRequest -Uri "$baseUrl/api/snapshot" -UseBasicParsing -TimeoutSec 3
        $data = $resp.Content | ConvertFrom-Json
        $bal = if ($data.usage -and $null -ne $data.usage.balance) { "{0:N2}" -f [double]$data.usage.balance } else { "--" }
        $rate = if ($data.usage -and $null -ne $data.usage.rate_per_hour) { "{0:N2}" -f [double]$data.usage.rate_per_hour } else { "0.00" }
        $sessions = @($data.sessions)

        if ($sessions.Count -eq 0) {
            $notify.Icon = $icons.idle
            $tip = "Colab: $bal CU | 0 phien (0.00/hr)"
            $infoItem.Text = "$bal CU | Khong co phien dang chay"
        } else {
            $s = $sessions[0]
            $acc = $s.accelerator
            $vramPct = if ($s.resources -and $s.resources.gpus.Count -gt 0) { [double]$s.resources.gpus[0].pct } else { 0 }
            $ramPct = if ($s.resources -and $s.resources.ram) { [double]$s.resources.ram.pct } else { 0 }
            $utilPct = if ($s.resources -and $s.resources.gpus.Count -gt 0) { [double]$s.resources.gpus[0].gpu_util } else { 0 }

            if ($vramPct -ge 95) {
                $notify.Icon = $icons.danger
                if ($script:balloonEnabled -and ((Get-Date) - $script:lastAlertTime).TotalSeconds -ge 60) {
                    $script:lastAlertTime = Get-Date
                    $notify.ShowBalloonTip(4000, "Colab VRAM cao", "$acc VRAM dat $vramPct%", [System.Windows.Forms.ToolTipIcon]::Warning)
                }
            } elseif ($ramPct -ge 90 -or $s.is_idle) {
                $notify.Icon = $icons.warn
            } else {
                $notify.Icon = $icons.ok
            }

            $tip = "Colab: $bal CU | $acc VRAM $vramPct% | Util $utilPct% | $rate/hr"
            $infoItem.Text = "$bal CU ($rate/hr) | $acc VRAM $vramPct% | RAM $ramPct%"
        }

        if ($tip.Length -gt 63) { $tip = $tip.Substring(0, 63) }
        $notify.Text = $tip
    } catch {
        $notify.Icon = $icons.danger
        $notify.Text = "Colab Monitor: Mat ket noi server"
        $infoItem.Text = "Mat ket noi toi $baseUrl"
    }
}

$timer.Add_Tick($updateAction)
& $updateAction
$timer.Start()

$exitItem.Add_Click({
    $timer.Stop()
    $notify.Visible = $false
    $notify.Dispose()
    if ($script:serverProc -and -not $script:serverProc.HasExited) {
        try { Stop-Process -Id $script:serverProc.Id -Force } catch {}
    }
    [System.Windows.Forms.Application]::Exit()
})

[System.Windows.Forms.Application]::Run()
