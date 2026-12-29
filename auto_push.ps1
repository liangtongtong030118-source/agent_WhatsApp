<#
============================================================
  每日自动上传到 GitHub — agent_WhatsApp 项目
============================================================
做什么：
  1. 暂存当天全部变更（git add -A，排除项由 .gitignore 控制）
  2. 自动生成"上传说明"：日期 + 变更文件清单 + 增减行数
  3. 用该说明作为提交信息提交，并推送到 GitHub 的 main 分支
  4. 全过程写入 auto_push.log，方便事后核对是否推送成功

谁在调用：
  Windows 计划任务 "WhatsAppAgent_AutoPush_GitHub"，每天 09:00 自动执行
  也可以手动双击 auto_push.bat 立即推送一次
============================================================
#>

[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

Set-Location -LiteralPath (Split-Path -Parent $MyInvocation.MyCommand.Path)

$log = Join-Path (Get-Location) 'auto_push.log'
$Date = Get-Date -Format 'yyyy-MM-dd'
$Time = Get-Date -Format 'HH:mm:ss'

function Write-Log {
    param([string]$Text, [string]$Color = 'Gray')
    Write-Host $Text -ForegroundColor $Color
    if ((Test-Path -LiteralPath $log) -and ((Get-Item -LiteralPath $log).Length -gt 5MB)) {
        Move-Item -LiteralPath $log -Destination "$log.old" -Force
    }
    Add-Content -LiteralPath $log -Value ("[$Date $Time] " + $Text) -Encoding UTF8
}

Write-Log '==============================================' 'Cyan'
Write-Log "  自动上传到 GitHub  $Date $Time" 'Cyan'
Write-Log '==============================================' 'Cyan'

# ---------- 1. 暂存变更 ----------
$addOut = git add -A 2>&1 | Out-String
if ($LASTEXITCODE -ne 0) {
    Write-Log '[失败] git add 出错，已中止：' 'Red'
    if ($addOut.Trim()) { Write-Log $addOut.Trim() 'Red' }
    exit 1
}

# ---------- 2. 无变更则结束 ----------
$changedFiles = @(git -c core.quotepath=false diff --cached --name-only)
if ($changedFiles.Count -eq 0) {
    Write-Log '[提示] 今天没有任何文件变更，跳过推送。' 'Yellow'
    exit 0
}

# ---------- 3. 生成变更说明 ----------
$numStatLines = @(git -c core.quotepath=false diff --cached --numstat)
$addDelMap = @{}
foreach ($nl in $numStatLines) {
    if ($nl -match '^(\S+)\s+(\S+)\s+(.+)$') {
        $rawPath = $Matches[3]
        $addDelMap[$rawPath] = "$($Matches[1])/$($Matches[2])"
    }
}

$nameStatusLines = @(git -c core.quotepath=false diff --cached --name-status)
$details = @()
foreach ($line in $nameStatusLines) {
    $parts = $line -split "`t"
    if ($parts.Count -ge 2) {
        $code = $parts[0].Substring(0, 1)
        $path = if ($parts.Count -ge 3) { "$($parts[1]) -> $($parts[2])" } else { $parts[1] }
        $lookupPath = if ($parts.Count -ge 3) { $parts[2] } else { $parts[1] }
        $status = switch ($code) {
            'A' { '新增' } 'M' { '修改' } 'D' { '删除' } 'R' { '重命名' } 'C' { '复制' } default { $code }
        }
        $ad = $addDelMap[$lookupPath]
        if ($ad -match '^\d+/\d+$') {
            $adParts = $ad -split '/'
            $lineDesc = "+$($adParts[0]) 行 / -$($adParts[1]) 行"
        } else {
            $lineDesc = '二进制文件或其他变更'
        }
        $details += "- $path（$status：$lineDesc）"
    }
}

$statText = (git -c core.quotepath=false diff --cached --stat | Out-String).Trim()
$count = $changedFiles.Count
$commitMsg = "外贸 WhatsApp AI 客服系统（Chatwoot + 知识库 + 大模型）· $Date 更新`n`n" + ($details -join "`n") + "`n`n" + $statText

Write-Log "以下变更将被提交：$count 个文件" 'Green'
$details | ForEach-Object { Write-Log "  $_" }

# ---------- 4. 提交 ----------
$commitOut = git -c core.quotepath=false commit -m $commitMsg 2>&1 | Out-String
if ($LASTEXITCODE -ne 0) {
    Write-Log '[失败] git commit 出错，已撤回暂存并中止：' 'Red'
    if ($commitOut.Trim()) { Write-Log $commitOut.Trim() 'Red' }
    git reset | Out-Null
    exit 1
}

# ---------- 5. 推送到 GitHub ----------
$branch = (git branch --show-current 2>&1 | Out-String).Trim()
if (-not $branch) { $branch = 'main' }
$out = git push origin $branch 2>&1 | Out-String
if ($LASTEXITCODE -ne 0) {
    Write-Log '[失败] git push 失败：' 'Red'
    Write-Log $out 'Red'
    Write-Log '      常见原因：本机 SSH key 未加入 GitHub / 网络不通 / 远端有新提交。' 'Yellow'
    exit 1
}

Write-Log "[成功] $Time 已推送到 GitHub（$branch 分支），提交说明已写入提交历史。" 'Green'
exit 0