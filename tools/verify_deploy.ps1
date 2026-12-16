<#
  Post-deploy checks for the site and the published plugin package.

  Usage:
    powershell -NoProfile -ExecutionPolicy Bypass -File tools\verify_deploy.ps1 -RecordToken <token>
  The record token is the admin passphrase of the records page. Omit it to skip data checks.
#>
param(
    [string]$BaseUrl = 'https://apihk.burncloud.com',
    [string]$RecordToken = '',
    [string]$Server = 'root@apihk.burncloud.com'
)
$ErrorActionPreference = 'Continue'

$root = Split-Path -Parent $PSScriptRoot
$info = Get-Content -Raw -Encoding UTF8 (Join-Path $root 'plugin\burncloud_seedance\info.json') | ConvertFrom-Json
$version = [string]$info.version
$results = @()

function Add-Result([string]$name, [bool]$ok, [string]$detail) {
    $script:results += [pscustomobject]@{ Check = $name; Result = $(if ($ok) { 'PASS' } else { 'FAIL' }); Detail = $detail }
}

function Get-HttpCode([string]$url) {
    $code = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 $url
    return [int]$code
}

# PowerShell 5.1 调 curl.exe 时，-d '<json>' 里的双引号会被吃掉，服务端收到的是非法 JSON，
# 于是返回 400 而不是我们要断言的 401。改成先把 body 写成无 BOM 的临时文件再 --data-binary @file。
function New-ProbeBody([string]$json) {
    $path = Join-Path $env:TEMP ('probe_' + [guid]::NewGuid().ToString('N') + '.json')
    [IO.File]::WriteAllText($path, $json, (New-Object System.Text.UTF8Encoding($false)))
    return $path
}

# 1. 共用更新清单可访问、无 BOM；两个插件目录下发的是同一份
$manifestUrl = "$BaseUrl/plugin-market/burncloud_seedance/manifest.json"
$imageManifestUrl = "$BaseUrl/plugin-market/burncloud_image/manifest.json"
$tmp = Join-Path $env:TEMP ('manifest_' + [guid]::NewGuid().ToString('N') + '.json')
$tmpImage = Join-Path $env:TEMP ('manifest_image_' + [guid]::NewGuid().ToString('N') + '.json')
& curl.exe -s -o $tmp --max-time 20 $manifestUrl
& curl.exe -s -o $tmpImage --max-time 20 $imageManifestUrl
$bytes = [IO.File]::ReadAllBytes($tmp)
$hasBom = ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF)
$manifest = Get-Content -Raw -Encoding UTF8 $tmp | ConvertFrom-Json
Add-Result 'manifest reachable' ($null -ne $manifest) $manifestUrl
Add-Result 'manifest no BOM' (-not $hasBom) $(if ($hasBom) { 'starts with EF BB BF' } else { 'ok' })

$entries = @($manifest.plugins)
if (-not $entries.Count -and $manifest.plugin_id) { $entries = @($manifest) }
Add-Result 'manifest has plugins' ($entries.Count -ge 1) "plugins=$($entries.Count)"

$hashA = (Get-FileHash -LiteralPath $tmp -Algorithm SHA256).Hash.ToLower()
$hashB = (Get-FileHash -LiteralPath $tmpImage -Algorithm SHA256).Hash.ToLower()
Add-Result 'both market dirs share one manifest' ($hashA -eq $hashB) "seedance=$hashA image=$hashB"

# 2. 每个插件：远端版本与线上包 sha256 都要和本地一致
foreach ($entry in $entries) {
    $pluginId = [string]$entry.plugin_id
    $localInfoPath = Join-Path $root "plugin\$pluginId\info.json"
    $localVersion = 'n/a'
    if (Test-Path -LiteralPath $localInfoPath) {
        $localVersion = [string](Get-Content -Raw -Encoding UTF8 $localInfoPath | ConvertFrom-Json).version
    }
    Add-Result "$pluginId version = local" ([string]$entry.version -eq $localVersion) "remote=$($entry.version) local=$localVersion"

    $pkgTmp = Join-Path $env:TEMP ("pkg_" + $pluginId + '_' + [guid]::NewGuid().ToString('N') + '.zip')
    & curl.exe -s -o $pkgTmp --max-time 60 ([string]$entry.download_url)
    $sha = (Get-FileHash -LiteralPath $pkgTmp -Algorithm SHA256).Hash.ToLower()
    Add-Result "$pluginId package sha256 matches" ($sha -eq ([string]$entry.sha256).ToLower()) $sha
    Remove-Item -LiteralPath $pkgTmp -Force -ErrorAction SilentlyContinue
}

# 2b. 覆盖安装用的完整安装包
$bundle = $manifest.bundle
if ($bundle -and $bundle.download_url) {
    $bundleTmp = Join-Path $env:TEMP ('bundle_' + [guid]::NewGuid().ToString('N') + '.zip')
    & curl.exe -s -o $bundleTmp --max-time 120 ([string]$bundle.download_url)
    $bundleSha = (Get-FileHash -LiteralPath $bundleTmp -Algorithm SHA256).Hash.ToLower()
    Add-Result 'bundle package sha256 matches' ($bundleSha -eq ([string]$bundle.sha256).ToLower()) $bundleSha
    $bundleNames = @()
    try {
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $bz = [IO.Compression.ZipFile]::OpenRead($bundleTmp)
        $bundleNames = @($bz.Entries | ForEach-Object { ($_.FullName -split '/')[0] } | Sort-Object -Unique)
        $bz.Dispose()
    } catch { }
    $expect = @($entries | ForEach-Object { [string]$_.plugin_id }) | Sort-Object
    Add-Result 'bundle contains both plugins' (($bundleNames | Sort-Object) -join ',' -eq ($expect -join ',')) ($bundleNames -join ', ')
    Remove-Item -LiteralPath $bundleTmp -Force -ErrorAction SilentlyContinue
} else {
    Add-Result 'bundle package sha256 matches' $false 'manifest has no bundle block'
}

# 3. pages
Add-Result 'comfyUI entry (200)' ((Get-HttpCode "$BaseUrl/comfyUI") -eq 200) "$BaseUrl/comfyUI"
Add-Result 'records page (200)' ((Get-HttpCode "$BaseUrl/plugin-market/burncloud_seedance/records.html") -eq 200) 'records.html'

# 4. endpoints reject anonymous access
$probeRecords = New-ProbeBody '{"status":"probe"}'
$noAuth = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 -X POST "$BaseUrl/v1/plugin/records" -H 'Content-Type: application/json' --data-binary "@$probeRecords"
Add-Result 'records API needs token' ([int]$noAuth -eq 401) "anonymous POST -> $noAuth"

$noToken = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 "$BaseUrl/api/plugin/records"
Add-Result 'records query needs token' ([int]$noToken -eq 401) "anonymous GET -> $noToken"

$noTokenModels = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 "$BaseUrl/api/plugin/models"
Add-Result 'models API needs token' ([int]$noTokenModels -eq 401) "anonymous GET -> $noTokenModels"

$noTokenUsers = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 "$BaseUrl/api/plugin/users"
Add-Result 'users API needs token' ([int]$noTokenUsers -eq 401) "anonymous GET -> $noTokenUsers"

$noTokenMe = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 "$BaseUrl/api/plugin/me"
Add-Result 'session API needs token' ([int]$noTokenMe -eq 401) "anonymous GET -> $noTokenMe"

$noTokenMyTokens = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 "$BaseUrl/api/plugin/my-tokens"
Add-Result 'my-tokens API needs session' ([int]$noTokenMyTokens -eq 401) "anonymous GET -> $noTokenMyTokens"

$probeLogin = New-ProbeBody '{"username":"__probe__","password":"__probe__"}'
$badLogin = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 -X POST "$BaseUrl/api/plugin/login" -H 'Content-Type: application/json' --data-binary "@$probeLogin"
Add-Result 'console login rejects bad credentials' ([int]$badLogin -eq 401) "bad POST -> $badLogin"

$badAppLogin = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 -X POST "$BaseUrl/v1/plugin/login" -H 'Content-Type: application/json' --data-binary "@$probeLogin"
Add-Result 'app login endpoint rejects bad credentials' ([int]$badAppLogin -eq 401) "bad POST -> $badAppLogin"

# 4b. 大语言模型配置接口（客户端取配置用；这一块的鉴权也必须拦匿名）
$noTokenLlm = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 "$BaseUrl/api/plugin/llm-credential?user=__probe__"
Add-Result 'llm credential API needs token' ([int]$noTokenLlm -eq 401) "anonymous GET -> $noTokenLlm"

$noTokenUserTokens = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 "$BaseUrl/api/plugin/user-tokens?user=__probe__"
Add-Result 'user tokens API needs token' ([int]$noTokenUserTokens -eq 401) "anonymous GET -> $noTokenUserTokens"

$noTokenAccounts = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 "$BaseUrl/api/plugin/llm-accounts"
Add-Result 'accounts API needs token' ([int]$noTokenAccounts -eq 401) "anonymous GET -> $noTokenAccounts"

$noTokenSiteUsers = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 "$BaseUrl/api/plugin/site-users?q=__probe__"
Add-Result 'site users API needs token' ([int]$noTokenSiteUsers -eq 401) "anonymous GET -> $noTokenSiteUsers"

$noTokenLlmClient = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 "$BaseUrl/v1/plugin/llm-credential"
Add-Result 'client llm credential needs token' ([int]$noTokenLlmClient -eq 401) "anonymous GET -> $noTokenLlmClient"

$badLlmClient = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 "$BaseUrl/v1/plugin/llm-credential" -H 'Authorization: Bearer __probe__'
Add-Result 'client llm credential rejects bad token' ([int]$badLlmClient -eq 401) "bad token -> $badLlmClient"

# 5. with the admin token the query works
if ($RecordToken) {
    # 口令走请求头，不放 URL（URL 会进网关访问日志）
    $body = & curl.exe -s --max-time 20 -H "X-Record-Token: $RecordToken" "$BaseUrl/api/plugin/records?limit=1"
    $ok = $false
    $count = 'n/a'
    try {
        $parsed = $body | ConvertFrom-Json
        $ok = [bool]$parsed.success
        $count = $parsed.data.count
    } catch { }
    Add-Result 'records query with token' $ok "count=$count"

    $modelsBody = & curl.exe -s --max-time 20 -H "X-Record-Token: $RecordToken" "$BaseUrl/api/plugin/models"
    $modelsOk = $false
    $modelCount = 'n/a'
    $live = 'n/a'
    try {
        $parsedModels = $modelsBody | ConvertFrom-Json
        $modelsOk = [bool]$parsedModels.success
        $modelCount = $parsedModels.data.models.Count
        $live = $parsedModels.data.live
    } catch { }
    Add-Result 'models catalog reachable' $modelsOk "models=$modelCount live=$live"

    # 大语言模型配置：读一个不存在的账号，验证接口通、并且下发了固定地址
    $llmBody = & curl.exe -s --max-time 20 -H "X-Record-Token: $RecordToken" "$BaseUrl/api/plugin/llm-credential?user=__probe__"
    $llmOk = $false
    $llmBase = ''
    $llmConfigured = 'n/a'
    try {
        $parsedLlm = $llmBody | ConvertFrom-Json
        $llmOk = [bool]$parsedLlm.success
        $llmBase = [string]$parsedLlm.data.base_url
        $llmConfigured = [string]$parsedLlm.data.configured
    } catch { }
    Add-Result 'llm credential API reachable' ($llmOk -and [bool]$llmBase) "base_url=$llmBase configured=$llmConfigured"

    # 不存在的账号应当 404（说明这条确实查了站点库，而不是无脑回 200）
    $probeTokens = & curl.exe -s -o NUL -w '%{http_code}' --max-time 20 -H "X-Record-Token: $RecordToken" "$BaseUrl/api/plugin/user-tokens?user=__probe__"
    Add-Result 'user tokens API rejects unknown account' ([int]$probeTokens -eq 404) "unknown user -> $probeTokens"

    $accountsBody = & curl.exe -s --max-time 20 -H "X-Record-Token: $RecordToken" "$BaseUrl/api/plugin/llm-accounts"
    $accountsOk = $false
    $accountsCount = 'n/a'
    $accountsSiteOk = 'n/a'
    try {
        $parsedAccounts = $accountsBody | ConvertFrom-Json
        $accountsOk = [bool]$parsedAccounts.success
        $accountsCount = $parsedAccounts.data.count
        $accountsSiteOk = $parsedAccounts.data.site_ok
    } catch { }
    Add-Result 'accounts list reachable' $accountsOk "count=$accountsCount site_ok=$accountsSiteOk"

    $siteUsersBody = & curl.exe -s --max-time 20 -H "X-Record-Token: $RecordToken" "$BaseUrl/api/plugin/site-users?q=__probe__"
    $siteUsersOk = $false
    $siteUsersCount = 'n/a'
    try {
        $parsedSiteUsers = $siteUsersBody | ConvertFrom-Json
        $siteUsersOk = [bool]$parsedSiteUsers.success
        $siteUsersCount = $parsedSiteUsers.data.count
    } catch { }
    Add-Result 'site users search reachable' $siteUsersOk "count=$siteUsersCount"

} else {
    Add-Result 'records query with token' $true 'skipped (no -RecordToken)'
    Add-Result 'models catalog reachable' $true 'skipped (no -RecordToken)'
    Add-Result 'llm credential API reachable' $true 'skipped (no -RecordToken)'
    Add-Result 'user tokens API rejects unknown account' $true 'skipped (no -RecordToken)'
    Add-Result 'accounts list reachable' $true 'skipped (no -RecordToken)'
    Add-Result 'site users search reachable' $true 'skipped (no -RecordToken)'
}

# 6. gateway container is up
$ps = ssh $Server "docker ps --filter name=burncloud-upload --format '{{.Status}}'"
Add-Result 'gateway container running' (($ps -join '') -match 'Up') ($ps -join ' ')

$siteUsersLine = ssh $Server "docker logs --tail 80 burncloud-upload 2>&1 | grep -o 'site_users=[a-z:]*' | tail -1"
Add-Result 'gateway site accounts wired' (($siteUsersLine -join '') -match 'site_users=on') ($siteUsersLine -join ' ')

$pwVerifyLine = ssh $Server "docker logs --tail 80 burncloud-upload 2>&1 | grep -o 'pw_verify=[a-z:,]*' | tail -1"
Add-Result 'gateway password verify ready' (($pwVerifyLine -join '') -match 'pw_verify=ok') ($pwVerifyLine -join ' ')

Remove-Item -LiteralPath $tmp, $tmpImage, $probeRecords, $probeLogin -Force -ErrorAction SilentlyContinue

$results | Format-Table -AutoSize
$failed = ($results | Where-Object { $_.Result -eq 'FAIL' }).Count
if ($failed -gt 0) { Write-Host "$failed check(s) failed"; exit 1 }
Write-Host 'all checks passed'
