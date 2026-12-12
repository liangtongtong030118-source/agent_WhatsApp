param(
  [string]$Provider = 'ssh',
  [int]$Port = 3000
)
$ErrorActionPreference = 'Continue'
$out = Join-Path $env:TEMP 'wa_tunnel.out'

if ($Provider -eq 'cloudflared') {
  # Cloudflare 匿名快速隧道：经常被限流(429)，可用时最稳定
  $exe = Join-Path $env:LOCALAPPDATA 'cloudflared\cloudflared.exe'
  & $exe tunnel --url "http://localhost:$Port" --no-autoupdate *>> $out
} else {
  # localhost.run：免费、无需账号，走 SSH 反向隧道
  ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=NUL -o ServerAliveInterval=30 `
      -o ExitOnForwardFailure=yes -o ConnectTimeout=20 -T -R "80:localhost:$Port" nokey@localhost.run *>> $out
}
