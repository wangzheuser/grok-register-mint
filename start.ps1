# Grok Register Mint - dev 启动脚本
# 作者: wangqiupei
#
# 功能:
#   1. 切到 dev 分支（dev 方式启动）
#   2. 检测并安装依赖（uv sync）
#   3. 清理上次残留的注册进程 + 占用（自动化 chrome / 孤儿 python）
#   4. 检测出网依赖 Resin 代理（9200，仅检测提示，不结束外部服务）
#   5. 启动可视化配置界面：在界面上编辑 config.json 全部配置并保存，
#      再点「保存并启动注册」开跑
#   6. Ctrl+C 强制结束脚本，并连带关闭配置界面及派生的注册/chrome 进程树

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$RootDir = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).Path }
Set-Location $RootDir

# 启动的配置界面进程对象，Ctrl+C / 退出时据此清理进程树
$script:GuiProc = $null

function Log  { param([string]$m) Write-Host "[start] $m" -ForegroundColor Cyan }
function Warn { param([string]$m) Write-Host "[warn ] $m" -ForegroundColor Yellow }
function Die  { param([string]$m) Write-Host "[error] $m" -ForegroundColor Red; exit 1 }

# ── 杀掉一个进程及其整棵子进程树（taskkill /T 递归）───────────────────
function Stop-ProcessTree {
    param([int]$ProcessId)
    if (-not $ProcessId) { return }
    try { taskkill /PID $ProcessId /T /F 2>$null | Out-Null } catch {}
}

# ── 0. 前置命令检测 ────────────────────────────────────────────────
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Die "未找到 git" }
if (-not (Get-Command uv  -ErrorAction SilentlyContinue)) {
    Die "未找到 uv，请先安装：https://docs.astral.sh/uv/getting-started/installation/"
}

# ── 1. 切到 dev 分支 ──────────────────────────────────────────────
$branch = (git rev-parse --abbrev-ref HEAD).Trim()
if ($branch -ne 'dev') {
    Log "当前分支 $branch，切换到 dev ..."
    git checkout dev 2>&1 | Out-Host
    if ($LASTEXITCODE -ne 0) { Die "切换 dev 分支失败（可能有未提交改动，请先处理）" }
} else {
    Log "已在 dev 分支"
}

# ── 2. 检测并安装依赖 ─────────────────────────────────────────────
Log "同步依赖（uv sync）..."
uv sync 2>&1 | Out-Host
if ($LASTEXITCODE -ne 0) { Die "依赖同步失败" }

# ── 3. 清理上次残留的注册进程 / 占用 ───────────────────────────────
# 注册机本身不监听固定端口，真正会“占用并干扰新一轮”的是上次异常退出残留的
# 自动化 chrome（DrissionPage auto_port 占随机端口）和跑注册的孤儿 python。
Log "清理上次残留的注册相关进程 ..."

$killedChrome = 0
Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and ($_.CommandLine -match 'grok_reg_chrome|DrissionPage|remote-debugging-port') } |
    ForEach-Object {
        Stop-ProcessTree -ProcessId $_.ProcessId
        $killedChrome++
    }
if ($killedChrome -gt 0) { Log "  已结束 $killedChrome 个残留自动化 chrome" }

$selfPid = $PID
$killedPy = 0
Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object {
        $_.ProcessId -ne $selfPid -and $_.CommandLine -and
        ($_.CommandLine -match 'register_cli|grok_register')
    } |
    ForEach-Object {
        Stop-ProcessTree -ProcessId $_.ProcessId
        $killedPy++
    }
if ($killedPy -gt 0) { Log "  已结束 $killedPy 个残留注册 python 进程" }
if (($killedChrome + $killedPy) -eq 0) { Log "  无残留进程，环境干净" }

# ── 4. 检测出网依赖 Resin 代理（9200）────────────────────────────
$resinUp = $false
try {
    $conn = Test-NetConnection -ComputerName '127.0.0.1' -Port 9200 -WarningAction SilentlyContinue
    $resinUp = $conn.TcpTestSucceeded
} catch { $resinUp = $false }
if ($resinUp) {
    Log "Resin 代理 9200 在线"
} else {
    Warn "Resin 代理 9200 未监听：注册出网可能失败（若 config.json 用了该代理）"
}

# ── 5. 启动可视化配置界面 ─────────────────────────────────────────
# 界面上可编辑 config.json 全部配置（开关/下拉/输入，每项带说明），保存后
# 可直接点「保存并启动注册」。注册在独立控制台窗口运行，与本界面解耦。
Write-Host ""
Log "启动配置界面 ..."
Write-Host "（在界面里编辑配置并保存，或点「保存并启动注册」开跑）" -ForegroundColor DarkGray
Write-Host "（按 Ctrl+C 可强制结束脚本并关闭配置界面）" -ForegroundColor DarkGray
Write-Host ""

try {
    $script:GuiProc = Start-Process -FilePath 'uv' `
        -ArgumentList @('run', 'python', '-m', 'grok_register.config_gui') `
        -NoNewWindow -PassThru

    # 轮询等待界面进程结束；Ctrl+C 会中断这里并进入 finally。
    while (-not $script:GuiProc.HasExited) {
        Start-Sleep -Milliseconds 400
    }
    Log "配置界面已关闭（exit=$($script:GuiProc.ExitCode)）"
}
finally {
    if ($script:GuiProc -and -not $script:GuiProc.HasExited) {
        Warn "正在关闭配置界面 ..."
        Stop-ProcessTree -ProcessId $script:GuiProc.Id
    }
    # 兜底：清掉本轮派生、可能脱离的自动化 chrome
    Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and ($_.CommandLine -match 'grok_reg_chrome|DrissionPage') } |
        ForEach-Object { Stop-ProcessTree -ProcessId $_.ProcessId }
    Log "已清理。"
}
