<#
  Upload dist\market artifacts to the site plugin market and verify sha256 remotely.
  Run build_release.ps1 first.

  两个插件各自上传自己的包；同一份 manifest.json 同时发到两个插件目录，
  这样任一插件打开界面都会看到同一份清单（发版即一起升级）。

  Usage: powershell -NoProfile -ExecutionPolicy Bypass -File tools\publish_market.ps1
#>
param(
    [string]$Server = 'root@apihk.burncloud.com',
    [string]$MarketRoot = '/home/core/data/nginx/html/plugin-market'
)
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$marketDir = Join-Path $root 'dist\market'
$manifest = Join-Path $marketDir 'manifest.json'

if (-not (Test-Path -LiteralPath $manifest)) { throw "missing artifact: $manifest (run build_release.ps1)" }

# manifest 不能带 UTF-8 BOM，否则部分客户端解析会失败
$head = [IO.File]::ReadAllBytes($manifest)[0..2]
if ($head[0] -eq 0xEF -and $head[1] -eq 0xBB -and $head[2] -eq 0xBF) {
    throw 'manifest.json contains a BOM; rebuild with build_release.ps1'
}

$entries = (Get-Content -Raw -Encoding UTF8 $manifest | ConvertFrom-Json).plugins
if (-not $entries -or -not $entries.Count) { throw 'manifest.json has no plugins entries' }

# 完整安装包（覆盖安装用）：一次覆盖两个插件
$bundle = (Get-Content -Raw -Encoding UTF8 $manifest | ConvertFrom-Json).bundle
if ($bundle -and $bundle.download_url) {
    $bundleName = Split-Path -Leaf ([string]$bundle.download_url)
    $bundlePath = Join-Path $marketDir $bundleName
    if (-not (Test-Path -LiteralPath $bundlePath)) { throw "missing artifact: $bundlePath (run build_release.ps1)" }
    $bundleSha = (Get-FileHash -LiteralPath $bundlePath -Algorithm SHA256).Hash.ToLower()
    if ($bundleSha -ne ([string]$bundle.sha256).ToLower()) {
        throw "bundle: manifest sha256 mismatch (local=$bundleSha manifest=$($bundle.sha256))"
    }
}

$pluginIds = @()
foreach ($entry in $entries) {
    $pluginId = [string]$entry.plugin_id
    $zipName = Split-Path -Leaf ([string]$entry.download_url)
    $zip = Join-Path $marketDir $zipName
    if (-not (Test-Path -LiteralPath $zip)) { throw "missing artifact: $zip (run build_release.ps1)" }

    $localSha = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLower()
    if ($localSha -ne ([string]$entry.sha256).ToLower()) {
        throw "$pluginId : manifest sha256 mismatch (local=$localSha manifest=$($entry.sha256))"
    }

    $remoteDir = "$MarketRoot/$pluginId"
    Write-Host "uploading $pluginId $($entry.version) ($localSha) -> $remoteDir"
    ssh $Server "mkdir -p $remoteDir"
    scp -q $zip $manifest "$Server`:$remoteDir/"
    if ($LASTEXITCODE -ne 0) { throw "scp failed: $pluginId" }

    $remote = ssh $Server "cd $remoteDir && sha256sum $zipName && head -c 3 manifest.json | od -An -tx1"
    $remoteSha = ($remote | Select-Object -First 1) -replace '^([0-9a-f]+).*$', '$1'
    if ($remoteSha.Trim().ToLower() -ne $localSha) {
        throw "$pluginId : remote sha256 mismatch (remote=$remoteSha local=$localSha)"
    }
    $pluginIds += $pluginId
}

if ($bundle -and $bundle.download_url) {
    $remoteDir = "$MarketRoot/burncloud_seedance"
    ssh $Server "mkdir -p $remoteDir"
    scp -q $bundlePath "$Server`:$remoteDir/"
    if ($LASTEXITCODE -ne 0) { throw 'scp failed: bundle' }
    $remote = ssh $Server "cd $remoteDir && sha256sum $bundleName"
    $remoteSha = ($remote | Select-Object -First 1) -replace '^([0-9a-f]+).*$', '$1'
    if ($remoteSha.Trim().ToLower() -ne $bundleSha) {
        throw "bundle: remote sha256 mismatch (remote=$remoteSha local=$bundleSha)"
    }
    Write-Host "uploaded bundle $bundleName ($bundleSha)"
}

Write-Host ""
Write-Host "published: $($pluginIds -join ', ')"
Write-Host "manifest :"
(Get-Content -Raw -Encoding UTF8 $manifest).Trim()
