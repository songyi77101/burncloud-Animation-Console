<#
  Build release artifacts for both plugins (video + image).

  Outputs:
    dist\market\burncloud_seedance-<version>.zip   -> /plugin-market/burncloud_seedance/
    dist\market\burncloud_image-<version>.zip      -> /plugin-market/burncloud_image/
    dist\market\manifest.json                      -> 共用更新清单（同时发布到两个插件目录）
    dist\BurnCloud-Plugin-<version>\               -> 安装包目录（含两个插件）
    dist\BurnCloud-插件安装包.zip                    -> 安装包
    dist\<title>-<version>-plugin-only.zip          -> 单插件包
    dist\archive\<version>\                         -> 非当前版本的旧产物自动归档到这里（不再堆积在 dist 根目录）

  Usage: powershell -NoProfile -ExecutionPolicy Bypass -File tools\build_release.ps1
#>
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

$root = Split-Path -Parent $PSScriptRoot
$pluginRoot = Join-Path $root 'plugin'
$installerTpl = Join-Path $pluginRoot 'installer'
$distDir = Join-Path $root 'dist'
$marketDir = Join-Path $distDir 'market'
$publicBase = 'https://apihk.burncloud.com/plugin-market'
$naming = Get-Content -Raw -Encoding UTF8 (Join-Path $PSScriptRoot 'artifacts.json') | ConvertFrom-Json

# 视频插件在前（安装包版本号沿用视频插件版本），图片插件跟随同一份更新清单
$plugins = @(
    @{ id = 'burncloud_seedance'; title = 'BurnCloud-Seedance'; changelog = (Join-Path $pluginRoot 'CHANGELOG.md') },
    @{ id = 'burncloud_image'; title = 'BurnCloud-Image'; changelog = (Join-Path $pluginRoot 'CHANGELOG-image.md') }
)

function New-ZipFromDir([string]$sourceDir, [string]$zipPath) {
    if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
    $srcPath = (Resolve-Path -LiteralPath $sourceDir).Path
    $zip = [IO.Compression.ZipFile]::Open($zipPath, [IO.Compression.ZipArchiveMode]::Create)
    try {
        Get-ChildItem -LiteralPath $srcPath -Recurse -File | Sort-Object FullName | ForEach-Object {
            $rel = $_.FullName.Substring($srcPath.Length + 1).Replace('\', '/')
            [IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
                $zip, $_.FullName, $rel, [IO.Compression.CompressionLevel]::Optimal) | Out-Null
        }
    } finally {
        $zip.Dispose()
    }
}

function Write-Utf8NoBom([string]$path, [string]$text) {
    $dir = Split-Path -Parent $path
    if ($dir -and -not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
    [IO.File]::WriteAllText($path, $text, (New-Object Text.UTF8Encoding($false)))
}

# 把非当前版本的旧产物移入 dist\archive\<版本>\，避免 dist 根目录和 market 越积越多。
# 只移动带版本号的产物；读不出版本号的一律不动（例如无版本号的安装包 BurnCloud-插件安装包.zip）。
function Move-StaleArtifactsToArchive([string]$currentVersion, [string[]]$keepNames) {
    $archiveDir = Join-Path $distDir 'archive'
    if (-not (Test-Path -LiteralPath $archiveDir)) { New-Item -ItemType Directory -Force -Path $archiveDir | Out-Null }

    $candidates = @()
    $candidates += Get-ChildItem -LiteralPath $distDir -File -Filter *.zip -ErrorAction SilentlyContinue
    $candidates += Get-ChildItem -LiteralPath $distDir -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -ne 'market' -and $_.Name -ne 'archive' }
    $candidates += Get-ChildItem -LiteralPath $marketDir -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -ne 'manifest.json' }

    foreach ($it in $candidates) {
        $name = $it.Name
        if ($keepNames -contains $name) { continue }
        $m = [regex]::Match($name, '(\d+\.\d+\.\d+)')
        if (-not $m.Success) { continue }
        $ver = $m.Groups[1].Value
        if ($ver -eq $currentVersion) { continue }

        $targetDir = Join-Path $archiveDir $ver
        New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
        $dest = Join-Path $targetDir $name
        if (Test-Path -LiteralPath $dest) {
            if (-not $it.PSIsContainer) {
                $h1 = (Get-FileHash -LiteralPath $it.FullName -Algorithm SHA256).Hash
                $h2 = (Get-FileHash -LiteralPath $dest -Algorithm SHA256).Hash
                if ($h1 -eq $h2) { Remove-Item -LiteralPath $it.FullName -Force; continue }
            }
            $dest = Join-Path $targetDir ($name + '__dup')
        }
        Move-Item -LiteralPath $it.FullName -Destination $dest
        Write-Host ("archive     : {0} -> archive\{1}\" -f $name, $ver)
    }
}

function Get-ChangelogLine([string]$path, [string]$version, [string]$fallback) {
    if (-not (Test-Path -LiteralPath $path)) { return $fallback }
    $lines = Get-Content -Encoding UTF8 $path
    $inSection = $false
    $buffer = @()
    foreach ($line in $lines) {
        if ($line -match '^##\s+(\S+)\s*$') {
            if ($inSection) { break }
            $inSection = ($Matches[1] -eq $version)
            continue
        }
        if ($inSection -and $line.Trim()) { $buffer += $line.Trim() }
    }
    if ($buffer.Count) { return ($buffer -join ' ') }
    return $fallback
}

if (-not (Test-Path -LiteralPath $marketDir)) { New-Item -ItemType Directory -Force -Path $marketDir | Out-Null }

$manifestEntries = @()
$stageRoot = Join-Path $env:TEMP ("plugin_stage_" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $stageRoot | Out-Null
$stages = @{}

foreach ($plugin in $plugins) {
    $pluginDir = Join-Path $pluginRoot $plugin.id
    $infoPath = Join-Path $pluginDir 'info.json'
    $mainPath = Join-Path $pluginDir 'main.py'
    if (-not (Test-Path -LiteralPath $infoPath)) { throw "missing info.json: $infoPath" }
    if (-not (Test-Path -LiteralPath $mainPath)) { throw "missing main.py: $mainPath" }
    if (-not (Test-Path -LiteralPath (Join-Path $pluginDir 'ui\index.html'))) {
        throw "ui/index.html is missing: $pluginDir"
    }

    $info = Get-Content -Raw -Encoding UTF8 $infoPath | ConvertFrom-Json
    $version = [string]$info.version
    if (-not $version) { throw "$($plugin.id): info.json has no version field" }
    $main = Get-Content -Raw -Encoding UTF8 $mainPath
    $marker = '_PLUGIN_VERSION = "' + $version + '"'
    if ($main -notlike "*$marker*") {
        throw "$($plugin.id): main.py _PLUGIN_VERSION does not match info.json ($version)"
    }

    Write-Host "building $($plugin.id) $version"

    # 插件载荷（永不打包 config.json / logs / release）
    $stage = Join-Path $stageRoot $plugin.id
    New-Item -ItemType Directory -Path $stage | Out-Null
    Copy-Item -LiteralPath $mainPath -Destination $stage
    Copy-Item -LiteralPath $infoPath -Destination $stage
    Copy-Item -LiteralPath (Join-Path $pluginDir 'ui') -Destination $stage -Recurse
    $stages[$plugin.id] = $stage

    # 市场包（根目录直接是插件文件，客户端解压即覆盖插件目录）
    $releaseZip = Join-Path $marketDir ("$($plugin.id)-$version.zip")
    New-ZipFromDir $stage $releaseZip

    # 单插件包（带 <plugin_id>/ 前缀）
    $singleStage = Join-Path $env:TEMP ("plugin_only_" + $plugin.id + "_" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path (Join-Path $singleStage $plugin.id) | Out-Null
    Copy-Item -Path (Join-Path $stage '*') -Destination (Join-Path $singleStage $plugin.id) -Recurse
    $pluginOnlyZip = Join-Path $distDir ("$($plugin.title)-$version$($naming.plugin_only_suffix)")
    New-ZipFromDir $singleStage $pluginOnlyZip
    Remove-Item -LiteralPath $singleStage -Recurse -Force

    $sha = (Get-FileHash -LiteralPath $releaseZip -Algorithm SHA256).Hash.ToLower()
    $changelog = Get-ChangelogLine $plugin.changelog $version ([string]$info.description)
    $manifestEntries += [ordered]@{
        plugin_id    = $plugin.id
        name         = [string]$info.name
        type         = [string]$info.type
        version      = $version
        download_url = "$publicBase/$($plugin.id)/$($plugin.id)-$version.zip"
        sha256       = $sha
        changelog    = $changelog
    }
}

# ---- 安装包：一次装两个插件 ----
$videoVersion = [string]$manifestEntries[0].version
$imageVersion = [string]$manifestEntries[1].version
if ($videoVersion -ne $imageVersion) {
    throw "两个插件版本必须一致（一起发版）：视频=$videoVersion 图片=$imageVersion"
}
$installerDir = Join-Path $distDir ([string]$naming.installer_dir_prefix + $videoVersion)
if (Test-Path -LiteralPath $installerDir) { Remove-Item -LiteralPath $installerDir -Recurse -Force }
New-Item -ItemType Directory -Path $installerDir | Out-Null
foreach ($plugin in $plugins) {
    $target = Join-Path $installerDir $plugin.id
    New-Item -ItemType Directory -Path $target | Out-Null
    Copy-Item -Path (Join-Path $stages[$plugin.id] '*') -Destination $target -Recurse
}
$readmeName = [string]$naming.readme_template
foreach ($tpl in (Get-ChildItem -LiteralPath $installerTpl -File)) {
    if ($tpl.Name -eq $readmeName) { continue }
    Copy-Item -LiteralPath $tpl.FullName -Destination $installerDir
}
$readmeTpl = Get-Content -Raw -Encoding UTF8 (Join-Path $installerTpl $readmeName)
$readmeText = $readmeTpl -replace '\{\{VERSION\}\}', $videoVersion
$readmeText = $readmeText -replace '\{\{IMAGE_VERSION\}\}', $imageVersion
Write-Utf8NoBom (Join-Path $installerDir $readmeName) $readmeText
$installerZip = Join-Path $distDir ([string]$naming.installer_zip)
New-ZipFromDir $installerDir $installerZip

# ---- 覆盖安装用的完整安装包：一次覆盖两个插件 ----
$bundleStage = Join-Path $env:TEMP ("plugin_bundle_" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $bundleStage | Out-Null
foreach ($plugin in $plugins) {
    $target = Join-Path $bundleStage $plugin.id
    New-Item -ItemType Directory -Path $target | Out-Null
    Copy-Item -Path (Join-Path $stages[$plugin.id] '*') -Destination $target -Recurse
}
$bundleZip = Join-Path $marketDir ("burncloud-plugins-$videoVersion.zip")
New-ZipFromDir $bundleStage $bundleZip
Remove-Item -LiteralPath $bundleStage -Recurse -Force
$bundleSha = (Get-FileHash -LiteralPath $bundleZip -Algorithm SHA256).Hash.ToLower()

# ---- 共用更新清单：两个插件都读这一份，发版即一起升级 ----
# 注意：顶层不能出现 plugin_id / version / download_url ——
# 老客户端看到这三个键会直接把整份清单当成"自己的条目"，从而找不到下载地址。
$manifest = [ordered]@{
    updated_at = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    bundle     = [ordered]@{
        version      = $videoVersion
        download_url = "$publicBase/burncloud_seedance/burncloud-plugins-$videoVersion.zip"
        sha256       = $bundleSha
        plugins      = @($plugins | ForEach-Object { $_.id })
    }
    plugins    = $manifestEntries
}
$manifestJson = ($manifest | ConvertTo-Json -Depth 6) -replace "`r`n", "`n"
Write-Utf8NoBom (Join-Path $marketDir 'manifest.json') $manifestJson

Remove-Item -LiteralPath $stageRoot -Recurse -Force

# 收尾：把非当前版本的旧产物归档，dist 根目录只留当前版
Move-StaleArtifactsToArchive -currentVersion $videoVersion -keepNames @([string]$naming.installer_zip)

Write-Host ""
foreach ($entry in $manifestEntries) {
    Write-Host ("{0,-22} {1,-8} sha256 {2}" -f $entry.plugin_id, $entry.version, $entry.sha256)
}
Write-Host ""
Write-Host "market      : $marketDir"
Write-Host "installer   : $installerZip"
Write-Host "bundle      : $bundleZip"
Write-Host "manifest    : $(Join-Path $marketDir 'manifest.json')"
Write-Host "archive     : $(Join-Path $distDir 'archive')"
