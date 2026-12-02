param(
    [string]$TargetDir = "$env:USERPROFILE\.gemini\config\plugins\colab-monitor",
    [string]$NodeBuildDir = "$env:LOCALAPPDATA\colab-monitor-app-build"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path

if (-not (Test-Path (Join-Path $NodeBuildDir "node_modules\@modelcontextprotocol\ext-apps"))) {
    New-Item -ItemType Directory -Force -Path $NodeBuildDir | Out-Null
    Push-Location $NodeBuildDir
    try {
        if (-not (Test-Path "package.json")) { npm init -y | Out-Null }
        npm install @modelcontextprotocol/ext-apps esbuild --no-audit --no-fund | Out-Null
    } finally {
        Pop-Location
    }
}

$EsbuildCmd = Join-Path $NodeBuildDir "node_modules\.bin\esbuild.cmd"
$BridgeEntry = Join-Path $Root "plugin-src\mcp-bridge.js"
$BundleJsPath = Join-Path $NodeBuildDir "mcp-bridge.bundle.js"

$oldNodePath = $env:NODE_PATH
$env:NODE_PATH = Join-Path $NodeBuildDir "node_modules"
try {
    & $EsbuildCmd $BridgeEntry --bundle --format=iife --platform=browser --target=es2020 --minify "--outfile=$BundleJsPath"
} finally {
    if ($null -eq $oldNodePath) { Remove-Item Env:NODE_PATH -ErrorAction SilentlyContinue } else { $env:NODE_PATH = $oldNodePath }
}
if ($LASTEXITCODE -ne 0) {
    throw "esbuild failed with exit code $LASTEXITCODE"
}

$BundleJs = [System.IO.File]::ReadAllText($BundleJsPath, [System.Text.Encoding]::UTF8)
$BundleJs = $BundleJs -replace '</script', '<\/script'

$IndexHtml = [System.IO.File]::ReadAllText((Join-Path $Root "static\index.html"), [System.Text.Encoding]::UTF8)
$Placeholder = "<!-- MCP_BRIDGE_PLACEHOLDER -->"
if (-not $IndexHtml.Contains($Placeholder)) {
    throw "Placeholder $Placeholder not found in static\index.html"
}
$AppHtml = $IndexHtml.Replace($Placeholder, "<script>$BundleJs</script>")

# Ensure plugin directories exist and sync files cleanly
$UiDir = Join-Path $TargetDir "ui"
$AssetsDir = Join-Path $TargetDir "assets"
$SkillDir = Join-Path $TargetDir "skills\colab-monitor"
New-Item -ItemType Directory -Force -Path $TargetDir, $UiDir, $AssetsDir, $SkillDir | Out-Null

[System.IO.File]::WriteAllText((Join-Path $UiDir "app.html"), $AppHtml, [System.Text.UTF8Encoding]::new($false))
Copy-Item (Join-Path $Root "collector.py") (Join-Path $TargetDir "collector.py") -Force
Copy-Item (Join-Path $Root "mcp_server.py") (Join-Path $TargetDir "mcp_server.py") -Force
Copy-Item (Join-Path $Root "LICENSE") (Join-Path $TargetDir "LICENSE") -Force
Copy-Item (Join-Path $Root "plugin-src\plugin.json") (Join-Path $TargetDir "plugin.json") -Force
$McpCfg = [System.IO.File]::ReadAllText((Join-Path $Root "plugin-src\mcp_config.json"), [System.Text.Encoding]::UTF8)
$PluginRootFwd = $TargetDir.Replace("\", "/")
$McpCfg = $McpCfg -replace '"command":\s*"\$\{PLUGIN_ROOT\}/([^"]+)"', ('"command": "' + $PluginRootFwd + '/$1"')
[System.IO.File]::WriteAllText((Join-Path $TargetDir "mcp_config.json"), $McpCfg, [System.Text.UTF8Encoding]::new($false))
Copy-Item (Join-Path $Root "plugin-src\README.md") (Join-Path $TargetDir "README.md") -Force
Copy-Item (Join-Path $Root "plugin-src\assets\logo.svg") (Join-Path $AssetsDir "logo.svg") -Force
Copy-Item (Join-Path $Root "plugin-src\skills\colab-monitor\SKILL.md") (Join-Path $SkillDir "SKILL.md") -Force

$VenvPy = Join-Path $TargetDir ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    $UvExe = (Get-Command uv -ErrorAction SilentlyContinue).Source
    if (-not $UvExe) {
        $UvExe = Join-Path $env:USERPROFILE ".local\hermes\bin\uv.exe"
    }
    if (-not (Test-Path $UvExe)) {
        throw "uv executable not found in PATH or $UvExe"
    }
    $ColabPy = Join-Path $env:APPDATA "uv\tools\google-colab-cli\Scripts\python.exe"
    $PyProbe = if (Test-Path $ColabPy) { $ColabPy } else { (Get-Command python -ErrorAction Stop).Source }
    $BasePy = & $PyProbe -c "import sys; print(sys.base_prefix + '\\python.exe')"
    & $UvExe venv (Join-Path $TargetDir ".venv") --python $BasePy
    & $UvExe pip install --python $VenvPy mcp google-colab-cli requests websocket-client
}

& $VenvPy -m py_compile (Join-Path $TargetDir "collector.py") (Join-Path $TargetDir "mcp_server.py")
if ($LASTEXITCODE -ne 0) {
    throw "py_compile failed inside plugin directory"
}

$HtmlBytes = (Get-Item (Join-Path $UiDir "app.html")).Length
Write-Output ("Plugin built cleanly at: {0}" -f $TargetDir)
Write-Output ("ui/app.html size: {0:N1} KB (limit 10240 KB)" -f ($HtmlBytes / 1024.0))
