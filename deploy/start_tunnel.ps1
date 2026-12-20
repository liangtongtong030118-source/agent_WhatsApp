param(
  [ValidateSet('ssh', 'cloudflared', 'named')]
  [string]$Provider = 'ssh',
  [int]$Port = 3000,
  [string]$ConfigPath = '',
  [string]$TunnelName = 'chatwoot'
)
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
$logDir = Join-Path $root 'logs'
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$out = Join-Path $logDir 'tunnel.log'
if ((Test-Path $out) -and ((Get-Item $out).Length -gt 10MB)) {
  Move-Item -LiteralPath $out -Destination "$out.old" -Force
}

if ($Provider -eq 'named') {
  if (-not $ConfigPath) {
    $ConfigPath = Join-Path $PSScriptRoot 'cloudflared\config.yml'
  }
  $exe = Join-Path $env:LOCALAPPDATA 'cloudflared\cloudflared.exe'
  & $exe tunnel run --config $ConfigPath $TunnelName *>> $out
} elseif ($Provider -eq 'cloudflared') {
  # Cloudflare 匿名快速隧道：经常被限流(429)，仅适合临时测试
  $exe = Join-Path $env:LOCALAPPDATA 'cloudflared\cloudflared.exe'
  & $exe tunnel --url "http://localhost:$Port" --no-autoupdate *>> $out
} else {
  # localhost.run：免费、无需账号，走 SSH 反向隧道（注意每次重启域名会变）
  ssh -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=30 `
      -o ExitOnForwardFailure=yes -o ConnectTimeout=20 -T -R "80:localhost:$Port" nokey@localhost.run *>> $out
}
