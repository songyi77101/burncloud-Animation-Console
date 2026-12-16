$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path

# 一次安装两个插件：视频插件进 video_plugins，图片插件进 image_plugins
$plugins = @(
    @{ Name = "burncloud_seedance"; Folder = "video_plugins" },
    @{ Name = "burncloud_image";    Folder = "image_plugins" }
)

foreach ($plugin in $plugins) {
    $source = Join-Path $scriptDir $plugin.Name
    if (-not (Test-Path -LiteralPath (Join-Path $source "main.py"))) {
        throw "Plugin source not found: $source\main.py"
    }
}

$appRoot = $scriptDir
$marker = Join-Path $appRoot "_internal\python-3.12\python.exe"

if (-not (Test-Path -LiteralPath $marker)) {
    $parentRoot = Split-Path -Parent $scriptDir
    $parentMarker = Join-Path $parentRoot "_internal\python-3.12\python.exe"
    if (Test-Path -LiteralPath $parentMarker) {
        $appRoot = $parentRoot
    }
}

$marker = Join-Path $appRoot "_internal\python-3.12\python.exe"
if (-not (Test-Path -LiteralPath $marker)) {
    throw "App root not found. Put this folder next to the TypeTale executable and run again."
}

$roots = @(
    (Join-Path $appRoot "_internal\user_resources\plugins")
    (Join-Path $appRoot "user_resources\plugins")
)

foreach ($root in $roots) {
    foreach ($plugin in $plugins) {
        $source = Join-Path $scriptDir $plugin.Name
        $target = Join-Path $root (Join-Path $plugin.Folder $plugin.Name)
        New-Item -ItemType Directory -Force -Path $target | Out-Null
        Copy-Item -Path (Join-Path $source "*") -Destination $target -Recurse -Force
        Write-Host "Installed to: $target"
    }
}

Write-Host ""
Write-Host "Install complete. Restart TypeTale, then pick the plugin in video model settings and image model settings."
