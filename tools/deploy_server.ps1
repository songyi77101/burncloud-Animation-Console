<#
  Deploy the server side to apihk.burncloud.com:
    - gateway  (upload + record service, own container "burncloud-upload")
    - web      (records.html -> /plugin-market/burncloud_seedance/)
    - nginx    (site config snapshot, backup + syntax test + reload)
  Nothing else on the host is touched: NewAPI and the shared MySQL/Redis stay as is.

  Usage: powershell -NoProfile -ExecutionPolicy Bypass -File tools\deploy_server.ps1
#>
param(
    [string]$Server = 'root@apihk.burncloud.com',
    [string]$GatewayDir = '/home/core/data/burncloud-upload',
    [string]$NginxConfDir = '/home/core/data/nginx/conf.d',
    [string]$NginxContainer = 'burncloud-cn-nginx',
    [string]$WebDir = '/home/core/data/nginx/html/plugin-market/burncloud_seedance'
)
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'

# ---- 1. gateway service ----
Write-Host '[1/3] gateway service'
scp -q (Join-Path $root 'server\gateway\burncloud_upload_service.py') "$Server`:$GatewayDir/burncloud_upload_service.py"
scp -q (Join-Path $root 'server\gateway\docker-compose.yml') "$Server`:$GatewayDir/docker-compose.yml"
scp -q (Join-Path $root 'server\gateway\Dockerfile') "$Server`:$GatewayDir/Dockerfile"
scp -q (Join-Path $root 'server\gateway\.env.example') "$Server`:$GatewayDir/.env.example"
# 代码打进镜像，所以用 --build；构建失败时旧容器继续跑
ssh $Server "cd $GatewayDir && mkdir -p data records && docker compose up -d --build 2>&1 | tail -3; sleep 2; docker ps --filter name=burncloud-upload --format '{{.Names}} {{.Status}}'; docker logs --tail 3 burncloud-upload"

# ---- 2. web page ----
Write-Host ''
Write-Host '[2/3] web page'
scp -q (Join-Path $root 'server\web\records.html') "$Server`:$WebDir/records.html"

# ---- 3. nginx config (backup, test, reload, rollback on failure) ----
Write-Host ''
Write-Host '[3/3] nginx config'
$remoteConf = "$NginxConfDir/apihk.burncloud.com.conf"
$backup = "$remoteConf.bak-$stamp"
scp -q (Join-Path $root 'server\nginx\apihk.burncloud.com.conf') "$Server`:/tmp/apihk.conf.new"
$script = @"
cd $NginxConfDir &&
cp -a apihk.burncloud.com.conf $backup &&
cp /tmp/apihk.conf.new apihk.burncloud.com.conf &&
docker exec $NginxContainer nginx -t 2>&1 | tail -2
"@
$test = ssh $Server $script
$test | ForEach-Object { Write-Host "  $_" }
if ($LASTEXITCODE -ne 0 -or ($test -join ' ') -notmatch 'successful') {
    Write-Host '  nginx test failed, rolling back'
    ssh $Server "cd $NginxConfDir && cp -a $backup apihk.burncloud.com.conf && docker exec $NginxContainer nginx -t 2>&1 | tail -1"
    throw 'nginx config rolled back'
}
ssh $Server "docker exec $NginxContainer nginx -s reload && echo reloaded"

Write-Host ''
Write-Host "done. backup kept at $backup"
Write-Host 'next: powershell -File tools\verify_deploy.ps1 -RecordToken <record token>'
