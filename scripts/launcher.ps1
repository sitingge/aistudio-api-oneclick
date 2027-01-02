#Requires -Version 5.1
<#
.SYNOPSIS
    aistudio-api PowerShell 控制台与浏览器扩展引导器（Web 控制台仍在 http://localhost:8080/pool）。
.DESCRIPTION
    1. 首次启动：弹出风险告知，征得用户同意后引导选择 Google Chrome 或 Microsoft Edge 并安装
       「AI Studio PG · Cookie 同步」扩展；若不同意则跳过扩展安装，进入 Web 控制台手动导入模式。
    2. 后续启动：自动拉起本机网关服务，若已启用扩展则自动在您自己的真实浏览器打开 Google PG
       完成无感知 Cookie 同步（只更新号池已有账号），并打开 Web 控制台。
#>
[CmdletBinding()]
param(
    [int]$Port = 0,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Continue"
try {
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [Console]::InputEncoding = $utf8NoBom
    [Console]::OutputEncoding = $utf8NoBom
    $OutputEncoding = $utf8NoBom
} catch {}

# 禁用 Windows 控制台 QuickEdit（快速编辑）模式，防止误点窗口选中文本导致控制台输出阻塞假死
try {
    if (-not ("Win32ConsoleQuickEdit" -as [type])) {
        Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class Win32ConsoleQuickEdit {
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern IntPtr GetStdHandle(int nStdHandle);
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool GetConsoleMode(IntPtr hConsoleHandle, out uint lpMode);
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool SetConsoleMode(IntPtr hConsoleHandle, uint dwMode);
    public static void Disable() {
        IntPtr handle = GetStdHandle(-10);
        if (handle == IntPtr.Zero || handle == new IntPtr(-1)) return;
        uint mode;
        if (!GetConsoleMode(handle, out mode)) return;
        mode = (mode & ~0x0040u) | 0x0080u;
        SetConsoleMode(handle, mode);
    }
}
"@ -ErrorAction SilentlyContinue
    }
    [Win32ConsoleQuickEdit]::Disable()
} catch {}

$ScriptDir = if (-not [string]::IsNullOrWhiteSpace($PSScriptRoot)) { $PSScriptRoot } else { (Get-Location).Path }
$Root = [System.IO.Path]::GetFullPath("$ScriptDir\..")
Set-Location $Root

$ListenHost = ""
if (-not [string]::IsNullOrWhiteSpace($env:AISTUDIO_HOST)) {
    $ListenHost = $env:AISTUDIO_HOST.Trim()
}
if ($Port -le 0 -and $env:AISTUDIO_PORT -match '^\d+$') {
    $Port = [int]$env:AISTUDIO_PORT
}
# 兼容 .env 中的 AISTUDIO_PORT / AISTUDIO_HOST
$DotEnvPath = Join-Path $Root ".env"
if (($Port -le 0 -or [string]::IsNullOrWhiteSpace($ListenHost)) -and (Test-Path $DotEnvPath)) {
    foreach ($ln in (Get-Content $DotEnvPath -ErrorAction SilentlyContinue)) {
        if ($Port -le 0 -and $ln -match '^\s*AISTUDIO_PORT\s*=\s*(\d+)') {
            $Port = [int]$Matches[1]
        }
        if ([string]::IsNullOrWhiteSpace($ListenHost) -and $ln -match '^\s*AISTUDIO_HOST\s*=\s*([^\s#]+)') {
            $ListenHost = $Matches[1].Trim().Trim('"').Trim("'")
        }
    }
}
# 兼容 config.yaml 中的 server.port / server.host（网页控制台自定义端口）
$CfgYamlPath = if ($env:AISTUDIO_CONFIG_FILE) { $env:AISTUDIO_CONFIG_FILE } else { Join-Path $Root "config.yaml" }
if (($Port -le 0 -or [string]::IsNullOrWhiteSpace($ListenHost)) -and (Test-Path $CfgYamlPath)) {
    $inServerSection = $false
    foreach ($ln in (Get-Content $CfgYamlPath -Encoding UTF8 -ErrorAction SilentlyContinue)) {
        if ($ln -match '^\s*server\s*:\s*(#.*)?$') {
            $inServerSection = $true
            continue
        }
        if ($inServerSection) {
            if ($ln -match '^\S') { $inServerSection = $false; continue }
            if ($Port -le 0 -and $ln -match '^\s+port\s*:\s*(\d+)') {
                $candPort = [int]$Matches[1]
                if ($candPort -ge 1 -and $candPort -le 65535) { $Port = $candPort }
            }
            if ([string]::IsNullOrWhiteSpace($ListenHost) -and $ln -match '^\s+host\s*:\s*([^\s#]+)') {
                $ListenHost = $Matches[1].Trim().Trim('"').Trim("'")
            }
        }
    }
}
if ($Port -le 0) { $Port = 8080 }
if ([string]::IsNullOrWhiteSpace($ListenHost)) { $ListenHost = "0.0.0.0" }
if (-not $NoBrowser -and $env:AISTUDIO_NO_BROWSER -eq "1") {
    $NoBrowser = $true
}

$PyExe = Join-Path $Root ".venv\Scripts\python.exe"
$SetupPs1 = Join-Path $Root "scripts\setup-portable.ps1"
$UpdaterPy = Join-Path $Root "scripts\updater.py"
$ExtensionDir = Join-Path $Root "extension"
$FirefoxExtensionDir = Join-Path $Root "extension-firefox"
$DataDir = if ($env:AISTUDIO_DATA_DIR) { $env:AISTUDIO_DATA_DIR } else { Join-Path $Root "data" }
$PrefsPath = Join-Path $DataDir "launcher_prefs.json"
$ExtensionId = "pofkahaefknkpngnlamncaghpekkdola"
$FirefoxExtensionId = "aistudio-pg-cookie-sync@aistudio-api.local"
$PgUrl = "https://aistudio.google.com/prompts/new_chat"
$PanelUrl = "http://localhost:$Port/"
$AccountsUrl = "http://localhost:$Port/accounts"
$HealthUrl = "http://127.0.0.1:$Port/health"
$ExtStatusUrl = "http://127.0.0.1:$Port/pool/extension/status"
$ExtTriggerUrl = "http://127.0.0.1:$Port/pool/extension/trigger"
$ExtBrowsersLaunchUrl = "http://127.0.0.1:$Port/pool/extension/browsers/launch"

$script:ServerProc = $null
$script:UpdateCache = $null
$script:UpdateCheckedAt = [datetime]::MinValue

function Write-Banner {
    param([string]$Subtitle = "Google PG 号池网关 · PowerShell 引导控制台")
    Write-Host ""
    Write-Host "┌──────────────────────────────────────────────────────────────────┐" -ForegroundColor Cyan
    Write-Host ("│  {0,-62}  │" -f "aistudio-api  /  $Subtitle") -ForegroundColor Cyan
    Write-Host "└──────────────────────────────────────────────────────────────────┘" -ForegroundColor Cyan
}

function Write-Tag {
    param(
        [string]$Tag,
        [string]$Message,
        [ConsoleColor]$Color = [ConsoleColor]::Gray
    )
    Write-Host ("[{0}] " -f $Tag) -ForegroundColor $Color -NoNewline
    Write-Host $Message
}

function Test-PythonEnvReady {
    if (-not (Test-Path $PyExe)) { return $false }
    try {
        & $PyExe -c "import fastapi, httpx, pydantic, yaml, uvicorn, dotenv, tzdata, multipart" 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Ensure-PythonEnv {
    if (-not (Test-PythonEnvReady)) {
        if (Test-Path $PyExe) {
            Write-Tag ".." "检测到 .venv 依赖不完整或环境已损坏，正在自动修复安装依赖..." Yellow
        } else {
            Write-Tag ".." "首次运行，正在创建 .venv 并安装 Python 依赖..." Yellow
        }
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $SetupPs1
        if ($LASTEXITCODE -ne 0 -or -not (Test-PythonEnvReady)) {
            Write-Tag "!!" "Python 依赖安装失败，请按上方提示处理后重试。" Red
            return $false
        }
    }
    $signerExe = Join-Path $Root "waa-signer\bin\waa-signer.exe"
    if (-not (Test-Path $signerExe)) {
        Write-Tag "!!" "未找到 waa-signer.exe，服务能启动但调用上游模型会失败。" Yellow
    }
    return $true
}

function Load-Prefs {
    if (-not (Test-Path $PrefsPath)) { return $null }
    try {
        $raw = Get-Content $PrefsPath -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
        return $raw | ConvertFrom-Json
    } catch {
        return $null
    }
}

function Save-Prefs {
    param(
        [string]$Consent,
        [string]$Browser
    )
    if (-not (Test-Path $DataDir)) {
        New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
    }
    $obj = [ordered]@{
        consent      = $Consent
        browser      = $Browser
        extension_id = $ExtensionId
        updated_at   = (Get-Date).ToString("o")
    }
    $json = $obj | ConvertTo-Json -Depth 4
    [System.IO.File]::WriteAllText($PrefsPath, $json + "`n", [System.Text.UTF8Encoding]::new($false))
    return $obj
}

function Find-BrowserExe {
    param([ValidateSet("edge", "chrome", "firefox")][string]$Browser)
    if ($Browser -eq "edge") {
        $candidates = @(
            "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
            "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
            "$env:LOCALAPPDATA\Microsoft\Edge\Application\msedge.exe"
        )
        $regPath = "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe"
    } elseif ($Browser -eq "firefox") {
        $candidates = @(
            "$env:ProgramFiles\Mozilla Firefox\firefox.exe",
            "${env:ProgramFiles(x86)}\Mozilla Firefox\firefox.exe",
            "$env:LOCALAPPDATA\Mozilla Firefox\firefox.exe",
            "$env:ProgramFiles\Firefox Developer Edition\firefox.exe",
            "$env:ProgramFiles\Firefox Nightly\firefox.exe"
        )
        $regPath = "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\firefox.exe"
    } else {
        $candidates = @(
            "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
            "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
            "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
        )
        $regPath = "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
    }
    try {
        $reg = Get-ItemProperty $regPath -ErrorAction SilentlyContinue
        if ($reg -and $reg.'(default)' -and (Test-Path $reg.'(default)')) {
            return $reg.'(default)'
        }
    } catch {}
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c)) { return $c }
    }
    return $null
}

function Test-ExtensionInProfile {
    param([ValidateSet("edge", "chrome", "firefox")][string]$Browser)
    if ($Browser -eq "firefox") {
        $ffProfilesRoot = Join-Path $env:APPDATA "Mozilla\Firefox\Profiles"
        if (-not (Test-Path $ffProfilesRoot)) { return $false }
        $ffProfiles = Get-ChildItem $ffProfilesRoot -Directory -ErrorAction SilentlyContinue
        foreach ($prof in $ffProfiles) {
            if (Test-Path (Join-Path $prof.FullName "extensions\$FirefoxExtensionId.xpi")) { return $true }
            if (Test-Path (Join-Path $prof.FullName "extensions\$FirefoxExtensionId")) { return $true }
            $extJson = Join-Path $prof.FullName "extensions.json"
            if (Test-Path $extJson) {
                try {
                    $content = Get-Content $extJson -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
                    if ($content -and $content.Contains($FirefoxExtensionId)) { return $true }
                } catch {}
            }
        }
        return $false
    }
    $userRoot = if ($Browser -eq "edge") {
        Join-Path $env:LOCALAPPDATA "Microsoft\Edge\User Data"
    } else {
        Join-Path $env:LOCALAPPDATA "Google\Chrome\User Data"
    }
    if (-not (Test-Path $userRoot)) { return $false }
    $profiles = Get-ChildItem $userRoot -Directory -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -eq "Default" -or $_.Name -like "Profile *"
    }
    foreach ($prof in $profiles) {
        $extPath = Join-Path $prof.FullName "Extensions\$ExtensionId"
        if ((Test-Path $extPath) -and (Get-ChildItem $extPath -ErrorAction SilentlyContinue | Select-Object -First 1)) { return $true }
        foreach ($pfName in @("Secure Preferences", "Preferences")) {
            $prefFile = Join-Path $prof.FullName $pfName
            if (Test-Path $prefFile) {
                try {
                    $pdata = Get-Content $prefFile -Raw -Encoding UTF8 -ErrorAction SilentlyContinue | ConvertFrom-Json -ErrorAction Stop
                    if ($pdata.extensions -and $pdata.extensions.settings -and ($pdata.extensions.settings.PSObject.Properties.Name -contains $ExtensionId)) {
                        return $true
                    }
                } catch {}
            }
        }
    }
    return $false
}

function Select-BrowserInteractive {
    $edgeExe = Find-BrowserExe -Browser "edge"
    $chromeExe = Find-BrowserExe -Browser "chrome"
    $firefoxExe = Find-BrowserExe -Browser "firefox"
    Write-Host ""
    Write-Host "请选择要使用的您自己的浏览器（用于加载扩展与自动获取 Google PG Cookie）：" -ForegroundColor White
    Write-Host ("  1  Microsoft Edge   {0}" -f $(if ($edgeExe) { "[已检测到]" } else { "[未在默认路径找到]" })) -ForegroundColor $(if ($edgeExe) { "Green" } else { "DarkGray" })
    Write-Host ("  2  Google Chrome    {0}" -f $(if ($chromeExe) { "[已检测到]" } else { "[未在默认路径找到]" })) -ForegroundColor $(if ($chromeExe) { "Green" } else { "DarkGray" })
    Write-Host ("  3  Mozilla Firefox  {0}" -f $(if ($firefoxExe) { "[已检测到]" } else { "[未在默认路径找到]" })) -ForegroundColor $(if ($firefoxExe) { "Green" } else { "DarkGray" })
    while ($true) {
        $pick = (Read-Host "请选择浏览器 [1=Edge / 2=Chrome / 3=Firefox]").Trim()
        if ($pick -eq "1") { return "edge" }
        if ($pick -eq "2") { return "chrome" }
        if ($pick -eq "3") { return "firefox" }
        Write-Tag "!!" "请输入 1、2 或 3。" Yellow
    }
}

function Show-FirstRunConsent {
    Clear-Host
    Write-Banner -Subtitle "首次启动 · 风险告知与扩展安装确认"
    Write-Host ""
    Write-Host "【为什么改为用您自己的浏览器 + 专用扩展】" -ForegroundColor Yellow
    Write-Host "  · 旧版 Playwright/无头浏览器方式极易被 Google 拦截（报“此浏览器或应用可能不安全”）或拿到无效 Cookie。"
    Write-Host "  · 本方案直接使用您自己常用的 Chrome / Edge / Firefox，并配合项目内置专用扩展："
    Write-Host "    「AI Studio PG · Cookie 同步」（ID: $ExtensionId）" -ForegroundColor Cyan
    Write-Host ""
    Write-Host "【权限边界与安全风险告知（请仔细阅读）】" -ForegroundColor Yellow
    Write-Host "  1. 采集范围收敛：扩展仿照 Cookie-Editor 方式实现，但权限仅限 https://aistudio.google.com/*（谷歌 PG），"
    Write-Host "     不会读取其他网站的数据，也不会上传到任何第三方服务器。"
    Write-Host "  2. 仅更新号池：扩展把解密后的 PG Cookie 仅发送到本机 http://127.0.0.1:$Port，"
    Write-Host "     且服务端严格只更新「号池中已有的账号」，不会擅自把浏览器其他账号建进号池。"
    Write-Host "  3. 凭据风险提示：Cookie 等同于 Google 登录态，保存在本机 data\accounts\ 中。"
    Write-Host "     请勿将 data\ 目录外传，若需让他人访问控制台，请务必先设置 AISTUDIO_WEB_PASSWORD。"
    Write-Host "  4. 拒绝安装后果：若不同意安装扩展，将不会安装任何浏览器插件，您仍可进入 Web 控制台手动导出导入。"
    Write-Host ""
    Write-Host "  [1] 同意上述风险告知，安装 Google PG 专用同步扩展并自动获取 Cookie（推荐）" -ForegroundColor Green
    Write-Host "  [2] 不同意安装扩展，进入手动导入模式（不修改浏览器）" -ForegroundColor Gray
    Write-Host ""
    while ($true) {
        $ans = (Read-Host "请输入选择 [1/2]").Trim()
        if ($ans -eq "1") {
            $browser = Select-BrowserInteractive
            return (Save-Prefs -Consent "accepted" -Browser $browser)
        }
        if ($ans -eq "2") {
            return (Save-Prefs -Consent "declined" -Browser "edge")
        }
        Write-Tag "!!" "请输入 1 或 2。" Yellow
    }
}

function Test-GatewayHealth {
    try {
        $resp = Invoke-RestMethod -Uri $HealthUrl -Method Get -TimeoutSec 2 -ErrorAction Stop
        return ($resp.status -eq "ok")
    } catch {
        return $false
    }
}

# 控制台设置了管理密码时，本机启动器也要带上密码才能查询扩展状态
function Get-AdminAuthHeaders {
    $adminPwd = $env:AISTUDIO_WEB_PASSWORD
    if ([string]::IsNullOrWhiteSpace($adminPwd)) { $adminPwd = $env:AISTUDIO_ADMIN_PASSWORD }
    if ([string]::IsNullOrWhiteSpace($adminPwd) -and (Test-Path $DotEnvPath)) {
        foreach ($ln in (Get-Content $DotEnvPath -Encoding UTF8 -ErrorAction SilentlyContinue)) {
            if ($ln -match '^\s*AISTUDIO_(?:WEB|ADMIN)_PASSWORD\s*=\s*(\S.*)$') {
                $adminPwd = $Matches[1].Trim().Trim('"').Trim("'")
                if (-not [string]::IsNullOrWhiteSpace($adminPwd)) { break }
            }
        }
    }
    if ([string]::IsNullOrWhiteSpace($adminPwd)) { return @{} }
    $latin = [System.Text.Encoding]::GetEncoding("ISO-8859-1").GetString([System.Text.Encoding]::UTF8.GetBytes($adminPwd))
    return @{ Authorization = "Bearer $latin" }
}

function Test-IsAuthError($ErrorRecord) {
    try { return ([int]$ErrorRecord.Exception.Response.StatusCode) -in @(401, 403, 429) } catch { return $false }
}

function Invoke-Utf8Json {
    param(
        [string]$Uri,
        [string]$Method = "Get",
        [string]$Body = "",
        [int]$TimeoutSec = 5
    )
    $params = @{
        Uri             = $Uri
        Method          = $Method
        TimeoutSec      = $TimeoutSec
        UseBasicParsing = $true
        ErrorAction     = "Stop"
        Headers         = (Get-AdminAuthHeaders)
    }
    if ($Method -ne "Get" -and $Body -ne "") {
        $params["ContentType"] = "application/json; charset=utf-8"
        $params["Body"] = [System.Text.Encoding]::UTF8.GetBytes($Body)
    }
    $resp = Invoke-WebRequest @params
    $text = [System.Text.Encoding]::UTF8.GetString($resp.RawContentStream.ToArray())
    if ([string]::IsNullOrWhiteSpace($text)) { return $null }
    return ($text | ConvertFrom-Json)
}

function Get-ExtensionLiveStatus {
    $script:ExtStatusNeedsPassword = $false
    try {
        return Invoke-Utf8Json -Uri $ExtStatusUrl -Method "Get" -TimeoutSec 2
    } catch {
        $script:ExtStatusNeedsPassword = Test-IsAuthError $_
        return $null
    }
}

function Get-UpstreamUpdateStatus {
    param(
        [switch]$Force,
        [switch]$Fast,
        [string]$Channel = ""
    )
    if (-not (Test-Path $UpdaterPy) -or -not (Test-Path $PyExe)) {
        return $null
    }
    $now = Get-Date
    if (-not $Force -and [string]::IsNullOrWhiteSpace($Channel) -and $null -ne $script:UpdateCache -and (($now - $script:UpdateCheckedAt).TotalSeconds -lt 600)) {
        return $script:UpdateCache
    }
    try {
        $argsList = @($UpdaterPy, "check", "--root", $Root, "--timeout", $(if ($Fast) { "4" } else { "10" }))
        if ($Fast) { $argsList += "--fast" }
        if (-not [string]::IsNullOrWhiteSpace($Channel)) { $argsList += @("--channel", $Channel) }
        $raw = & $PyExe @argsList 2>$null
        $joined = ($raw -join "`n").Trim()
        if ([string]::IsNullOrWhiteSpace($joined)) {
            return $null
        }
        $parsed = $joined | ConvertFrom-Json
        if ($parsed) {
            $script:UpdateCache = $parsed
            $script:UpdateCheckedAt = $now
        }
        return $parsed
    } catch {
        return $null
    }
}

function Invoke-CheckAndUpdate {
    $selectedChannel = ""
    while ($true) {
        Write-Host ""
        Write-Tag ".." "正在检查上游 GitHub Releases 更新..." Yellow
        $info = Get-UpstreamUpdateStatus -Force -Channel $selectedChannel
        if (-not $info -or -not $info.ok) {
            $errMsg = if ($info -and $info.error) { $info.error } else { "无法获取上游更新信息，请检查网络连接或代理配置。" }
            Write-Tag "!!" $errMsg Red
            return
        }

        $curChannel = if ($info.channel) { [string]$info.channel } else { "stable" }
        $chLabel = if ($curChannel -eq "beta") { "测试版 (beta)" } else { "稳定版 (stable)" }
        $targetTypeLabel = if ($info.effective_release_label) { [string]$info.effective_release_label } else { $chLabel }

        Write-Host ""
        Write-Host "┌──────────────────────────────────────────────────────────────────┐" -ForegroundColor Cyan
        Write-Host ("│  上游 Release 更新检查: {0,-40} │" -f "$($info.repo) [$curChannel]") -ForegroundColor Cyan
        Write-Host "└──────────────────────────────────────────────────────────────────┘" -ForegroundColor Cyan

        $localVer = if ($info.local -and $info.local.release_tag) {
            "$($info.local.release_tag) ($($info.local.updated_at))"
        } elseif ($info.local -and $info.local.short_sha) {
            "$($info.local.short_sha) ($($info.local.updated_at))"
        } elseif ($info.local -and $info.local.updated_at) {
            "构建时间 $($info.local.updated_at)"
        } else {
            "未记录本地版本"
        }
        $remoteVer = if ($info.remote) {
            $rTag = if ($info.remote.tag_name) { $info.remote.tag_name } else { $info.remote.short_sha }
            "$rTag [$targetTypeLabel] ($($info.remote.date_local))"
        } else {
            "未知"
        }
        Write-Tag "通道" $chLabel Cyan
        Write-Tag "本地" $localVer Gray
        Write-Tag "上游" $remoteVer Cyan

        if ($info.available_channels) {
            $stTag = if ($info.available_channels.stable) { $info.available_channels.stable.tag_name } else { "暂无" }
            $btTag = if ($info.available_channels.beta) { $info.available_channels.beta.tag_name } else { "暂无" }
            Write-Tag "版本" "最新稳定版: $stTag  |  最新测试版: $btTag" DarkGray
        }

        if ($info.is_channel_switch) {
            if ($info.switch_direction -eq "to_beta") {
                Write-Tag "切换" "可将当前程序一键原地切换为测试版（保留 data/ 账号与 config.yaml，无需另下整包）！" Yellow
            } else {
                Write-Tag "切换" "可将当前程序一键原地切回稳定版（自动切回 FF152 签名器并保留全部数据与配置）！" Yellow
            }
        } elseif ($info.has_update) {
            Write-Tag "NEW" "检测到上游有新版本可更新！" Yellow
        } else {
            Write-Tag "OK" "当前已是该通道最新版本。" Green
        }

        if ($info.commits -and @($info.commits).Count -gt 0) {
            Write-Host ""
            $titleLabel = if ($info.has_update) { "─── 上游更新说明 ───" } else { "─── 最近发布说明 ───" }
            Write-Host $titleLabel -ForegroundColor Cyan
            foreach ($c in @($info.commits)) {
                Write-Host ("  [{0}] {1}" -f $c.sha, $c.date) -ForegroundColor Yellow -NoNewline
                $lines = @([string]$c.message -split "`r?`n")
                Write-Host ("  {0}" -f $lines[0]) -ForegroundColor White
                for ($li = 1; $li -lt $lines.Count; $li++) {
                    if (-not [string]::IsNullOrWhiteSpace($lines[$li])) {
                        Write-Host ("      {0}" -f $lines[$li]) -ForegroundColor Gray
                    }
                }
            }
        }

        Write-Host ""
        $otherChannel = if ($curChannel -eq "beta") { "stable" } else { "beta" }
        $otherLabel = if ($otherChannel -eq "beta") { "测试版" } else { "稳定版" }
        if ($info.has_update) {
            $ans = (Read-Host "输入 Y 立即更新 / 输入 C 切换到$otherLabel通道 / 输入 N 取消 [Y/c/n]").Trim().ToLower()
            if ($ans -eq "c") {
                $selectedChannel = $otherChannel
                continue
            }
            if ($ans -ne "" -and $ans -ne "y" -and $ans -ne "yes") {
                Write-Tag "提示" "已取消本次更新。" Gray
                return
            }
            $selectedChannel = $curChannel
            break
        } else {
            $ans = (Read-Host "当前已是最新：输入 Y 强制重新同步 / 输入 C 切换到$otherLabel通道 / 回车返回 [y/c/N]").Trim().ToLower()
            if ($ans -eq "c") {
                $selectedChannel = $otherChannel
                continue
            }
            if ($ans -ne "y" -and $ans -ne "yes") {
                return
            }
            $selectedChannel = $curChannel
            break
        }
    }

    Write-Tag ".." "正在停止网关服务以安全替换文件..." Yellow
    Stop-GatewayProcess
    Start-Sleep -Seconds 1

    Write-Tag ".." "正在下载并应用上游更新包（通道: $selectedChannel）..." Yellow
    try {
        $applyArgs = @($UpdaterPy, "apply", "--root", $Root)
        if (-not [string]::IsNullOrWhiteSpace($selectedChannel)) { $applyArgs += @("--channel", $selectedChannel) }
        # 严格分离 stdout 与 stderr，防止 stderr 诊断/警告文本污染 JSON 解析
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $PyExe
        $psi.WorkingDirectory = $Root
        $psi.UseShellExecute = $false
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
        $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
        $quotedArgs = $applyArgs | ForEach-Object { '"' + ([string]$_ -replace '"', '\"') + '"' }
        $psi.Arguments = ($quotedArgs -join ' ')
        $proc = [System.Diagnostics.Process]::Start($psi)
        $stdErrTask = $proc.StandardError.ReadToEndAsync()
        $applyStdout = ($proc.StandardOutput.ReadToEnd()).Trim()
        $proc.WaitForExit()
        $applyStderr = ($stdErrTask.GetAwaiter().GetResult()).Trim()
        $applyRes = $null
        if (-not [string]::IsNullOrWhiteSpace($applyStdout)) {
            try {
                $applyRes = $applyStdout | ConvertFrom-Json
            } catch {}
        }

        if (-not $applyRes -or -not $applyRes.ok) {
            $errDetail = if ($applyRes -and $applyRes.error) {
                $applyRes.error
            } elseif (-not [string]::IsNullOrWhiteSpace($applyStderr)) {
                $applyStderr
            } else {
                $applyStdout
            }
            Write-Tag "!!" "更新失败: $errDetail" Red
            Start-GatewayProcess | Out-Null
            return
        }

        $unchangedCount = if ($null -ne $applyRes.unchanged_count) { $applyRes.unchanged_count } else { 0 }
        $removedCount = if ($null -ne $applyRes.removed_count) { $applyRes.removed_count } else { 0 }
        $extraInfo = if ($removedCount -gt 0) { "，清理 $removedCount 个已废弃旧文件" } else { "" }
        Write-Tag "OK" ("更新完成！本次实际更新 {0} 个文件（跳过 {1} 个未改动文件{2}，保留 {3} 项本地数据/配置，版本: {4}）" -f $applyRes.updated_count, $unchangedCount, $extraInfo, $applyRes.skipped_count, $applyRes.remote.short_sha) Green
        if ($applyRes.bootstrapped) {
            Write-Tag "OK" "本次更新已自动先升级更新器并由新版更新器完成大规模文件同步。" Cyan
        }
        if ($applyRes.signer_updated) {
            $engineInfo = if ($applyRes.signer_check -and $applyRes.signer_check.engine) { "（引擎: $($applyRes.signer_check.engine)）" } else { "" }
            Write-Tag "OK" "本地签名器 waa-signer.exe 已同步更新并完成自检$engineInfo。" Green
        }
        if ($applyRes.failed_files -and @($applyRes.failed_files).Count -gt 0) {
            Write-Tag "!!" ("以下文件被其他进程占用未能替换，可关闭相关进程后重试: {0}" -f (@($applyRes.failed_files) -join ", ")) Yellow
        }
        if ($applyRes.extension_updated) {
            $extChanged = if ($applyRes.extension_changed_files -and @($applyRes.extension_changed_files).Count -gt 0) {
                "（" + ((@($applyRes.extension_changed_files) | Select-Object -First 5) -join ", ") + "）"
            } else { "" }
            Write-Tag "提示" "检测到浏览器扩展文件有实际变动$extChanged，请在 Edge/Chrome/Firefox 扩展页点击刷新扩展。" Yellow
        }
        if ($applyRes.deps_updated) {
            Write-Tag "提示" "检测到 Python 依赖清单有实际变化，如启动时报缺包可运行一次 install.bat 补齐依赖。" Yellow
        }

        # 清空缓存并刷新，让菜单中的 (new) 标志立即消失
        $script:UpdateCache = $null
        $script:UpdateCheckedAt = [datetime]::MinValue
        Get-UpstreamUpdateStatus -Force -Fast | Out-Null
    } catch {
        Write-Tag "!!" "更新过程发生异常: $_" Red
    }

    Write-Tag ".." "正在自动重启网关服务使新版代码生效..." Yellow
    if (Start-GatewayProcess -ForceRestart) {
        Write-Tag "OK" "网关服务已自动重启并恢复运行: $PanelUrl" Green
    } else {
        Write-Tag "!!" "自动重启网关失败，请尝试菜单 9 手动重启或查看 data\gateway.log。" Red
    }
}

function Get-LatestCodeTimestamp {
    $srcDir = Join-Path $Root "src\aistudio_api"
    if (-not (Test-Path $srcDir)) { return [datetime]::MinValue }
    $latest = Get-ChildItem -Path $srcDir -Recurse -File -Include *.py,*.html,*.js,*.css -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1
    if ($latest) { return $latest.LastWriteTime }
    return [datetime]::MinValue
}

function Start-GatewayProcess {
    param([switch]$ForceRestart)

    if (Test-GatewayHealth) {
        $needRestart = [bool]$ForceRestart
        if (-not $needRestart) {
            try {
                $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
                if ($conn) {
                    $proc = Get-Process -Id $conn.OwningProcess -ErrorAction SilentlyContinue
                    $latestTs = Get-LatestCodeTimestamp
                    if ($proc -and $latestTs -gt $proc.StartTime) {
                        Write-Tag ".." "检测到代码或前端已更新，正在重启旧网关 (PID=$($proc.Id))..." Yellow
                        $needRestart = $true
                    }
                }
            } catch {}
        }
        if (-not $needRestart) {
            Write-Tag "OK" "网关服务已在运行: http://localhost:$Port" Green
            return $true
        }
        Stop-GatewayProcess
        Start-Sleep -Seconds 1
    } else {
        # /health 超时或无响应时，检查端口是否仍被僵死进程占用，先清理以免重启触发 WinError 10048
        try {
            $staleConns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
            if ($staleConns) {
                $stalePids = @($staleConns | ForEach-Object { $_.OwningProcess } | Where-Object { $_ -gt 0 } | Select-Object -Unique)
                if ($stalePids.Count -gt 0) {
                    Write-Tag "!!" ("检测到端口 $Port 仍被无响应的旧进程占用 (PID=$($stalePids -join ', '))，正在自动清理...") Yellow
                    Stop-GatewayProcess
                    Start-Sleep -Seconds 1
                }
            }
        } catch {}
    }
    $signerExe = Join-Path $Root "waa-signer\bin\waa-signer.exe"
    $installPs1 = Join-Path $Root "scripts\install.ps1"
    if (-not (Test-Path -LiteralPath $signerExe) -and (Test-Path -LiteralPath $installPs1)) {
        Write-Tag ".." "未检测到本地签名器 waa-signer.exe，正在自动隔离下载编译并清理临时工具链..." Yellow
        & $installPs1
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $signerExe)) {
            Write-Tag "!!" "自动构建 waa-signer.exe 失败，请手动运行 install.bat 查看详细日志。" Red
            return $false
        }
    }
    Write-Tag ".." "正在启动 aistudio-api 网关服务（监听 ${ListenHost}:${Port}）..." Yellow
    $logFile = Join-Path $DataDir "gateway.log"
    if (-not (Test-Path $DataDir)) {
        New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
    }
    $env:PYTHONPATH = Join-Path $Root "src"
    # 不重定向 stdout/stderr，保留后端窗口实时运行与报错输出；同时 Python 自身会写入 data/gateway.log
    $script:ServerProc = Start-Process `
        -FilePath $PyExe `
        -ArgumentList @("main.py", "server", "--host", "$ListenHost", "--port", "$Port") `
        -WorkingDirectory $Root `
        -WindowStyle Minimized `
        -PassThru

    for ($i = 0; $i -lt 45; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-GatewayHealth) {
            Write-Tag "OK" "网关服务就绪: http://localhost:$Port (PID=$($script:ServerProc.Id))" Green
            return $true
        }
        if ($script:ServerProc -and $script:ServerProc.HasExited) {
            Write-Tag "!!" "网关进程提前退出 (ExitCode=$($script:ServerProc.ExitCode))，请检查 $logFile" Red
            try {
                $diagOut = & $PyExe -c "import aistudio_api.main" 2>&1
                if ($LASTEXITCODE -ne 0 -and $diagOut) {
                    Write-Host ""
                    Write-Host "─── 诊断捕获到的启动报错 ───" -ForegroundColor Yellow
                    ($diagOut | Select-Object -Last 15) | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
                    Write-Host "────────────────────────────" -ForegroundColor Yellow
                } elseif (Test-Path $logFile) {
                    Write-Host ""
                    Write-Host "─── gateway.log 末尾日志 ───" -ForegroundColor Yellow
                    Get-Content $logFile -Tail 15 -Encoding UTF8 | ForEach-Object { Write-Host "  $_" -ForegroundColor Gray }
                    Write-Host "────────────────────────────" -ForegroundColor Yellow
                }
            } catch {}
            return $false
        }
    }
    Write-Tag "!!" "等待网关就绪超时，请查看 $logFile" Red
    return $false
}

function Stop-LocalSignerProcesses {
    $stoppedSigner = $false
    try {
        $rootPrefix = $Root.TrimEnd('\') + '\'
        $procs = Get-CimInstance Win32_Process -Filter "Name='waa-signer.exe'" -ErrorAction SilentlyContinue
        foreach ($p in $procs) {
            $exePath = [string]$p.ExecutablePath
            if (-not [string]::IsNullOrWhiteSpace($exePath) -and $exePath.StartsWith($rootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
                Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
                $stoppedSigner = $true
            }
        }
    } catch {}
    return $stoppedSigner
}

function Stop-GatewayProcess {
    $stoppedAny = $false
    if ($script:ServerProc -and -not $script:ServerProc.HasExited) {
        try {
            Stop-Process -Id $script:ServerProc.Id -Force -ErrorAction SilentlyContinue
            $stoppedAny = $true
        } catch {}
        $script:ServerProc = $null
    }
    try {
        $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
        foreach ($c in $conns) {
            if ($c.OwningProcess -gt 0) {
                Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
                $stoppedAny = $true
            }
        }
    } catch {}
    if (Stop-LocalSignerProcesses) {
        $stoppedAny = $true
    }
    # 等待端口彻底释放（最多 5 秒），防止立刻重启时偶发 WinError 10048
    if ($stoppedAny) {
        for ($w = 0; $w -lt 20; $w++) {
            $stillListening = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
            if (-not $stillListening) { break }
            Start-Sleep -Milliseconds 250
        }
        Write-Tag "OK" "已停止端口 $Port 的网关服务。" Green
    } else {
        Write-Tag "提示" "未发现监听端口 $Port 的服务进程。" Gray
    }
}

function Open-UrlInBrowser {
    param(
        [string]$Url,
        [string]$Browser = "edge"
    )
    $exe = Find-BrowserExe -Browser $Browser
    try {
        if ($exe) {
            Start-Process -FilePath $exe -ArgumentList @($Url) | Out-Null
            return $true
        }
        Start-Process $Url | Out-Null
        return $true
    } catch {
        Write-Tag "!!" "打开浏览器失败 ($Url): $_" Yellow
        return $false
    }
}

function Install-ExtensionWizard {
    param(
        [ValidateSet("edge", "chrome", "firefox")][string]$Browser,
        [switch]$ForceGuide
    )
    $st = Get-ExtensionLiveStatus
    $alreadyProfile = Test-ExtensionInProfile -Browser $Browser
    $activeExtId = if ($Browser -eq "firefox") { $FirefoxExtensionId } else { $ExtensionId }
    if (-not $ForceGuide -and (($st -and $st.connected) -or $alreadyProfile)) {
        Write-Tag "OK" "已检测到扩展在 $Browser 中就绪 ($activeExtId)" Green
        return $true
    }

    if ($Browser -eq "firefox") {
        $ffManifest = Join-Path $FirefoxExtensionDir "manifest.json"
        $ffXpi = Join-Path $FirefoxExtensionDir "aistudio-pg-cookie-sync.xpi"
        Write-Host ""
        Write-Host "┌──────────────────────────────────────────────────────────────────┐" -ForegroundColor Yellow
        Write-Host ("│  正在安装浏览器扩展到: {0,-42} │" -f "Mozilla Firefox") -ForegroundColor Yellow
        Write-Host "└──────────────────────────────────────────────────────────────────┘" -ForegroundColor Yellow
        Write-Tag ".." "火狐扩展清单: $ffManifest" Cyan
        Write-Tag ".." "火狐 XPI 安装包: $ffXpi" Cyan
        try {
            Set-Clipboard -Value $ffManifest
            Write-Tag "OK" "已将火狐 manifest.json 路径自动复制到剪贴板！" Green
        } catch {
            Write-Tag "!!" "未能写入剪贴板，请手动复制上面的 manifest.json 路径。" Yellow
        }

        Write-Host ""
        Write-Host "  【标准版火狐（Firefox Release）3 步加载】" -ForegroundColor White
        Write-Host "    1. 在火狐地址栏打开：about:debugging#/runtime/this-firefox" -ForegroundColor Cyan
        Write-Host "    2. 点击【临时载入附加组件…】" -ForegroundColor Cyan
        Write-Host "    3. 文件框按 Ctrl + V 粘贴已复制的 manifest.json 路径 → 回车确认" -ForegroundColor Cyan
        Write-Host "  （注：若使用 Firefox Developer Edition / Nightly / ESR，可在 about:config 关闭" -ForegroundColor Gray
        Write-Host "    xpinstall.signatures.required 后直接把 aistudio-pg-cookie-sync.xpi 拖进 about:addons 永久安装）" -ForegroundColor Gray
        Write-Host ""

        Open-UrlInBrowser -Url "about:debugging#/runtime/this-firefox" -Browser "firefox" | Out-Null
    } else {
        $extPage = if ($Browser -eq "edge") { "edge://extensions" } else { "chrome://extensions" }
        $browserLabel = if ($Browser -eq "edge") { "Microsoft Edge" } else { "Google Chrome" }

        Write-Host ""
        Write-Host "┌──────────────────────────────────────────────────────────────────┐" -ForegroundColor Yellow
        Write-Host ("│  正在安装浏览器扩展到: {0,-42} │" -f $browserLabel) -ForegroundColor Yellow
        Write-Host "└──────────────────────────────────────────────────────────────────┘" -ForegroundColor Yellow
        Write-Tag ".." "扩展目录: $ExtensionDir" Cyan
        try {
            Set-Clipboard -Value $ExtensionDir
            Write-Tag "OK" "已将扩展目录路径自动复制到剪贴板！" Green
        } catch {
            Write-Tag "!!" "未能写入剪贴板，请手动复制上面的扩展目录路径。" Yellow
        }

        Write-Host ""
        Write-Host "  注意：现代 Chrome / Edge (137+) 已禁止命令行强制静默注入本地未上架扩展，" -ForegroundColor Gray
        Write-Host "  正在为您直接打开浏览器扩展页，仅需 3 步（约 5 秒）完成一次性安装：" -ForegroundColor White
        Write-Host "    1. 打开扩展页右上角/左下角的【开发人员模式】开关" -ForegroundColor Cyan
        Write-Host "    2. 点击【加载解压缩的扩展】" -ForegroundColor Cyan
        Write-Host "    3. 地址栏按 Ctrl + V 粘贴路径 → 回车 → 点【选择文件夹】" -ForegroundColor Cyan
        Write-Host ""

        Open-UrlInBrowser -Url $extPage -Browser $Browser | Out-Null
    }
    Write-Tag ".." "正在等待扩展连接本机网关（最多 90 秒，按任意键可跳过等待）..." Yellow

    for ($i = 0; $i -lt 60; $i++) {
        $live = Get-ExtensionLiveStatus
        if ($live -and $live.connected) {
            Write-Tag "OK" "检测到「AI Studio PG · Cookie 同步」扩展已连接成功！" Green
            return $true
        }
        if ($script:ExtStatusNeedsPassword) {
            Write-Tag "提示" "控制台已设置管理密码，启动器无法读取扩展状态。请在扩展弹窗里填写同一密码，并到 Web 控制台查看连接情况。" Yellow
            break
        }
        if ([Console]::KeyAvailable) {
            $null = [Console]::ReadKey($true)
            Write-Tag "提示" "已跳过等待；您也可稍后在浏览器加载扩展，扩展启用后会自动连接。" Gray
            break
        }
        Start-Sleep -Milliseconds 1500
    }
    return (Test-ExtensionInProfile -Browser $Browser)
}

function Invoke-OpenPgAndSync {
    param([string]$Browser)
    $didLaunch = $false
    try {
        $launchRes = Invoke-RestMethod -Uri $ExtBrowsersLaunchUrl -Method Post -Headers (Get-AdminAuthHeaders) -ContentType "application/json" -Body '{}' -TimeoutSec 10 -ErrorAction Stop
        $launchedCount = if ($launchRes.launched) { @($launchRes.launched).Count } else { 0 }
        $skippedCount = if ($launchRes.skipped) { @($launchRes.skipped).Count } else { 0 }
        if ($launchedCount -gt 0) {
            Write-Tag "OK" ("已自动启动 {0} 个已装扩展的浏览器配置文件打开 Google PG" -f $launchedCount) Green
            $didLaunch = $true
        } elseif ($skippedCount -gt 0) {
            Write-Tag "提示" ("有 {0} 个已装扩展浏览器在 Web 控制台被设为不自动启动，已跳过" -f $skippedCount) Gray
            $didLaunch = $true
        }
    } catch {}

    if (-not $didLaunch) {
        Write-Tag ".." "正在使用您的 $Browser 打开 Google AI Studio (PG)..." Yellow
        Open-UrlInBrowser -Url $PgUrl -Browser $Browser | Out-Null
    }
    Start-Sleep -Seconds 2
    try {
        $res = Invoke-Utf8Json -Uri $ExtTriggerUrl -Method "Post" -Body '{"open_browser":false,"force_tab":false,"reason":"powershell_startup"}' -TimeoutSec 12
        if ($res -and $res.ok) {
            Write-Tag "OK" ("PG Cookie 同步响应: {0}" -f $res.message) Green
        }
    } catch {}
}

function Show-StatusSummary {
    $prefs = Load-Prefs
    $gwOk = Test-GatewayHealth
    $st = if ($gwOk) { Get-ExtensionLiveStatus } else { $null }
    Write-Host ""
    if ($gwOk) {
        Write-Tag "OK" "网关运行中: $PanelUrl" Green
    } else {
        Write-Tag "!!" "网关未运行" Red
    }
    if ($prefs) {
        $modeText = if ($prefs.consent -eq "accepted") { "自动扩展同步 ($($prefs.browser))" } else { "手动导入模式（未装扩展）" }
        Write-Tag "提示" "当前模式: $modeText" Cyan
    }
    if ($st) {
        $extText = if ($st.connected) { "已连接 (v$($st.extension_version) / $($st.browser_hint))" } else { "未连接" }
        Write-Tag $(if ($st.connected) { "OK" } else { "!!" }) "扩展桥接: $extText" $(if ($st.connected) { "Green" } else { "Yellow" })
        if ($st.last_sync_result -and $st.last_sync_result.message) {
            Write-Tag "提示" "最近同步: $($st.last_sync_result.message)" Gray
        }
    } elseif ($gwOk -and $script:ExtStatusNeedsPassword) {
        Write-Tag "提示" "扩展桥接: 控制台已设置管理密码，请到 Web 控制台查看扩展状态" Gray
    }
}

# ==================== 主启动流程 ====================
if (-not (Ensure-PythonEnv)) {
    Read-Host "按回车退出"
    exit 1
}

$prefs = Load-Prefs
if (-not $prefs -or ($prefs.consent -notin @("accepted", "declined"))) {
    $prefs = Show-FirstRunConsent
}

Write-Banner
if (-not (Start-GatewayProcess)) {
    Read-Host "按回车退出"
    exit 1
}

if ($prefs.consent -eq "accepted") {
    $chosenBrowser = if ($prefs.browser -in @("edge", "chrome", "firefox")) { $prefs.browser } else { "edge" }
    Install-ExtensionWizard -Browser $chosenBrowser | Out-Null
    if (-not $NoBrowser) {
        Invoke-OpenPgAndSync -Browser $chosenBrowser
        Write-Tag "OK" "正在打开 Web 控制台: $PanelUrl" Green
        Open-UrlInBrowser -Url $PanelUrl -Browser $chosenBrowser | Out-Null
    }
} else {
    Write-Tag "提示" "您已选择不安装扩展（手动导入模式），请在 Web 控制台手动导入 Cookie。" Yellow
    if (-not $NoBrowser) {
        Open-UrlInBrowser -Url $AccountsUrl -Browser "edge" | Out-Null
    }
}

# ==================== 控制台交互菜单 ====================
function Get-DirectRotateEnabled {
    $ovPath = Join-Path $DataDir "keepalive_override.json"
    if (Test-Path $ovPath) {
        try {
            $j = Get-Content $ovPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($null -ne $j.allow_direct_rotate) { return [bool]$j.allow_direct_rotate }
        } catch {}
    }
    return $false
}

function Invoke-ToggleDirectRotate {
    $cur = Get-DirectRotateEnabled
    $ovPath = Join-Path $DataDir "keepalive_override.json"
    $prefsPath = Join-Path $DataDir "launcher_prefs.json"
    if (-not $cur) {
        Write-Host ""
        Write-Host "┌──────────────────────────────────────────────────────────────────┐" -ForegroundColor Yellow
        Write-Host "│  警告：即将开启「纯 VPS 无人值守直连续期」                       │" -ForegroundColor Yellow
        Write-Host "└──────────────────────────────────────────────────────────────────┘" -ForegroundColor Yellow
        Write-Host "  • 默认关闭，是为了防止与桌面浏览器同时在线触发 Google 风控登出。" -ForegroundColor Yellow
        Write-Host "  • 开启后将自动禁用扩展保活（browser_mode=off，停止扩展定时推送），"
        Write-Host "    改为由后端 Python 直接请求 RotateCookies 维持会话。"
        Write-Host "  • 开启后请勿同时在本地桌面浏览器长期登录使用同一批 Google 账号！"
        $ans = (Read-Host "确认开启并自动禁用扩展保活？输入 yes 确认（其他取消）").Trim().ToLower()
        if ($ans -ne "yes") {
            Write-Tag "提示" "已取消，保持默认关闭。" Yellow
            return
        }
        $ov = @{}
        if (Test-Path $ovPath) {
            try {
                $existing = Get-Content $ovPath -Raw -Encoding UTF8 | ConvertFrom-Json
                foreach ($p in $existing.PSObject.Properties) { $ov[$p.Name] = $p.Value }
            } catch {}
        }
        $ov["allow_direct_rotate"] = $true
        $ov["browser_mode"] = "off"
        New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
        [System.IO.File]::WriteAllText($ovPath, ($ov | ConvertTo-Json -Depth 5), (New-Object System.Text.UTF8Encoding($false)))
        $prefs = Load-Prefs
        if (-not $prefs) { $prefs = @{} }
        Save-Prefs -Consent "declined" -Browser $(if ($prefs.browser) { $prefs.browser } else { "edge" }) | Out-Null
        try {
            $body = @{ allow_direct_rotate = $true; browser_mode = "off" } | ConvertTo-Json
            Invoke-RestMethod -Uri "$PanelUrl/pool/cookies" -Method Put -Body $body -ContentType "application/json" -TimeoutSec 3 | Out-Null
        } catch {}
        Write-Tag "OK" "已开启「纯 VPS 无人值守直连续期」，并自动禁用扩展保活。" Green
    } else {
        $ans = (Read-Host "当前已开启「纯 VPS 无人值守直连续期」，确定关闭吗？(y/N)").Trim().ToLower()
        if ($ans -ne "y" -and $ans -ne "yes") {
            Write-Tag "提示" "已取消。" Yellow
            return
        }
        $ov = @{}
        if (Test-Path $ovPath) {
            try {
                $existing = Get-Content $ovPath -Raw -Encoding UTF8 | ConvertFrom-Json
                foreach ($p in $existing.PSObject.Properties) { $ov[$p.Name] = $p.Value }
            } catch {}
        }
        $ov["allow_direct_rotate"] = $false
        New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
        [System.IO.File]::WriteAllText($ovPath, ($ov | ConvertTo-Json -Depth 5), (New-Object System.Text.UTF8Encoding($false)))
        try {
            $body = @{ allow_direct_rotate = $false } | ConvertTo-Json
            Invoke-RestMethod -Uri "$PanelUrl/pool/cookies" -Method Put -Body $body -ContentType "application/json" -TimeoutSec 3 | Out-Null
        } catch {}
        Write-Tag "OK" "已关闭「纯 VPS 无人值守直连续期」。如需恢复扩展保活，请选 5。" Green
    }
}

function Invoke-StorageCli {
    param(
        [Parameter(Mandatory = $true)]
        [ValidateSet("inspect", "cleanup")]
        [string]$Action
    )
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $PyExe
    $psi.WorkingDirectory = $Root
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = New-Object System.Text.UTF8Encoding($false)
    $psi.StandardErrorEncoding = New-Object System.Text.UTF8Encoding($false)
    $srcPath = Join-Path $Root "src"
    $prevPyPath = $psi.EnvironmentVariables["PYTHONPATH"]
    $psi.EnvironmentVariables["PYTHONPATH"] = if ([string]::IsNullOrWhiteSpace($prevPyPath)) { $srcPath } else { "$srcPath;$prevPyPath" }
    $psi.EnvironmentVariables["PYTHONUTF8"] = "1"
    $quotedRoot = '"' + ($Root.TrimEnd('\') -replace '"', '\"') + '"'
    $quotedData = '"' + ($DataDir.TrimEnd('\') -replace '"', '\"') + '"'
    $psi.Arguments = "-X utf8 -m aistudio_api.infrastructure.utils.storage_cleanup $Action --root $quotedRoot --data-dir $quotedData"

    $proc = [System.Diagnostics.Process]::Start($psi)
    $errTask = $proc.StandardError.ReadToEndAsync()
    $outText = ($proc.StandardOutput.ReadToEnd()).Trim()
    $proc.WaitForExit()
    $errText = ($errTask.GetAwaiter().GetResult()).Trim()
    $exitCode = $proc.ExitCode
    if ($exitCode -ne 0 -or [string]::IsNullOrWhiteSpace($outText)) {
        return @{
            ok     = $false
            error  = if (-not [string]::IsNullOrWhiteSpace($errText)) { ($errText -split "`r?`n" | Select-Object -Last 3) -join " | " } else { "exit=$exitCode" }
            result = $null
        }
    }
    $jsonLine = ($outText -split "`r?`n" | Where-Object { $_.Trim().StartsWith("{") } | Select-Object -Last 1)
    if ([string]::IsNullOrWhiteSpace($jsonLine)) { $jsonLine = $outText }
    try {
        $parsed = $jsonLine | ConvertFrom-Json
        return @{ ok = $true; error = ""; result = $parsed }
    } catch {
        return @{ ok = $false; error = "JSON 解析失败: $_"; result = $null }
    }
}

function Invoke-StorageCleanupMenu {
    if (-not (Test-Path $PyExe)) {
        Write-Tag "!!" "尚未初始化 .venv，请先启动一次服务再执行存储诊断。" Yellow
        return
    }
    Write-Host ""
    Write-Tag ".." "正在扫描当前目录磁盘占用（只读，不改动账号与配置）..." Cyan
    $scan = Invoke-StorageCli -Action "inspect"
    if (-not $scan.ok -or -not $scan.result) {
        Write-Tag "!!" ("扫描存储占用失败: {0}" -f $scan.error) Red
        return
    }
    $info = $scan.result
    Write-Host ""
    Write-Host ("  项目总占用: {0}（共 {1} 个文件） | 分区剩余: {2}" -f $info.total_size_text, $info.total_files, $info.disk_free_text) -ForegroundColor Cyan
    Write-Host ("  可安全回收: {0}" -f $info.reclaimable_size_text) -ForegroundColor $(if ($info.reclaimable_bytes -gt 0) { "Yellow" } else { "Green" })
    Write-Host "  ─── 可清理分类明细 ───" -ForegroundColor DarkGray
    foreach ($c in $info.categories) {
        if ($c.bytes -gt 0) {
            Write-Host ("    · {0,-34} {1,10}  ({2} 项)" -f $c.label, $c.size_text, $c.item_count) -ForegroundColor Yellow
        } else {
            Write-Host ("    · {0,-34} {1,10}" -f $c.label, "0 B") -ForegroundColor DarkGray
        }
    }
    Write-Host "  注：绝不触碰 data\accounts\ 账号 Cookie、config.yaml、.env 与统计数据。" -ForegroundColor Green
    if ($info.reclaimable_bytes -le 0) {
        Write-Tag "OK" "当前目录已经非常干净，无需清理。" Green
        return
    }
    $ans = (Read-Host "确认执行一键安全清理？(y/N)").Trim().ToLowerInvariant()
    if ($ans -ne "y" -and $ans -ne "yes") {
        Write-Tag "提示" "已取消清理。" Gray
        return
    }
    $clean = Invoke-StorageCli -Action "cleanup"
    if ($clean.ok -and $clean.result) {
        $res = $clean.result
        Write-Tag "OK" ("清理完成：已释放 {0}（共 {1} 项），当前项目总占用 {2}" -f $res.freed_text, $res.deleted_items, $res.storage.total_size_text) Green
        foreach ($w in $res.warnings) {
            Write-Tag "提示" $w Yellow
        }
        return
    }
    Write-Tag "!!" ("执行存储清理时发生异常: {0}" -f $clean.error) Red
}

function Get-AutostartShortcutPath {
    return (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup\Google 号池网关.lnk")
}

function Get-AutostartEnabled {
    return (Test-Path -LiteralPath (Get-AutostartShortcutPath))
}

function Invoke-ToggleAutostart {
    $lnk = Get-AutostartShortcutPath
    $cur = Test-Path -LiteralPath $lnk
    Write-Host ""
    if (-not $cur) {
        Write-Host "  当前状态：未开启开机自启动" -ForegroundColor Gray
        Write-Host "  开启后将在 Windows 启动文件夹创建快捷方式（与「设置开机自启.bat」和 Web 后台完全互通）：" -ForegroundColor Cyan
        Write-Host "    $lnk" -ForegroundColor DarkGray
        $ans = (Read-Host "确认开启开机自启动？(Y/n)").Trim().ToLowerInvariant()
        if ($ans -eq "n" -or $ans -eq "no") {
            Write-Tag "提示" "已取消，保持未开启。" Gray
            return
        }
        $shortcutScript = Join-Path $Root "scripts\create-desktop-shortcut.ps1"
        if (-not (Test-Path -LiteralPath $shortcutScript)) {
            Write-Tag "!!" "未找到 scripts\create-desktop-shortcut.ps1，无法创建开机自启快捷方式。" Red
            return
        }
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $shortcutScript -AutoStart
        if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $lnk)) {
            Write-Tag "OK" "已开启开机自启动：下次登录 Windows 将自动启动号池网关。" Green
        } else {
            Write-Tag "!!" "开启开机自启动失败，可尝试手动运行根目录「设置开机自启.bat」。" Red
        }
    } else {
        Write-Host "  当前状态：已开启开机自启动" -ForegroundColor Green
        Write-Host "  快捷方式位置：$lnk" -ForegroundColor DarkGray
        $ans = (Read-Host "确认关闭开机自启动？(Y/n)").Trim().ToLowerInvariant()
        if ($ans -eq "n" -or $ans -eq "no") {
            Write-Tag "提示" "已取消，继续保持开机自启。" Gray
            return
        }
        try {
            Remove-Item -LiteralPath $lnk -Force -ErrorAction Stop
            Write-Tag "OK" "已关闭开机自启动，下次登录不会自动启动。" Green
        } catch {
            Write-Tag "!!" ("移除启动项失败: {0}" -f $_) Red
        }
    }
}

while ($true) {
    $updStatus = Get-UpstreamUpdateStatus -Fast
    $hasUpstreamUpdate = [bool]($updStatus -and $updStatus.ok -and $updStatus.has_update)
    Write-Host ""
    Write-Host "┌──────────────────────────────────────────────────────────────────┐" -ForegroundColor DarkCyan
    Write-Host "│  aistudio-api 引导菜单（日常管理请在 Web 控制台操作）              │" -ForegroundColor DarkCyan
    Write-Host "└──────────────────────────────────────────────────────────────────┘" -ForegroundColor DarkCyan
    Write-Host "  1  启动/检查网关并打开 Google PG + Web 控制台"
    Write-Host "  2  立即打开 Google PG 同步 Cookie（仅更新号池已有账号）"
    Write-Host "  3  打开 Web 控制台 ($PanelUrl)"
    Write-Host "  4  安装 / 重装 / 切换浏览器扩展 (Chrome / Edge / Firefox)"
    Write-Host "  5  切换使用模式（自动扩展同步 / 手动导入模式）"
    Write-Host "  6  查看当前网关与扩展状态"
    Write-Host "  7  查看后端最近运行日志 (gateway.log)"
    Write-Host "  8  停止网关服务"
    Write-Host "  9  重启网关服务（更新代码或前端后使生效）"
    Write-Host " 10  检查更新" -NoNewline
    if ($hasUpstreamUpdate) {
        Write-Host "（new）" -ForegroundColor Yellow
    } else {
        Write-Host ""
    }
    $directRotateOn = Get-DirectRotateEnabled
    $autostartOn = Get-AutostartEnabled
    Write-Host " 11  纯 VPS 无人值守直连续期开关（当前：$(if ($directRotateOn) { '已开启，扩展保活已禁用' } else { '已关闭/默认' })）"
    Write-Host " 12  查看磁盘占用与一键安全瘦身（清理构建缓存/旧残留，不碰账号）"
    Write-Host " 13  开机自启动开关（当前：$(if ($autostartOn) { '已开启' } else { '已关闭' })）"
    Write-Host "  0  退出（停止本窗口拉起的服务）"
    $choice = (Read-Host "选择").Trim()

    switch ($choice) {
        "1" {
            if (Start-GatewayProcess) {
                $p = Load-Prefs
                $b = if ($p -and $p.browser) { $p.browser } else { "edge" }
                if ($p -and $p.consent -eq "accepted") {
                    Invoke-OpenPgAndSync -Browser $b
                    Open-UrlInBrowser -Url $PanelUrl -Browser $b | Out-Null
                } else {
                    Open-UrlInBrowser -Url $AccountsUrl -Browser $b | Out-Null
                }
            }
        }
        "2" {
            $p = Load-Prefs
            $b = if ($p -and $p.browser) { $p.browser } else { "edge" }
            Invoke-OpenPgAndSync -Browser $b
        }
        "3" {
            $p = Load-Prefs
            $b = if ($p -and $p.browser) { $p.browser } else { "edge" }
            Open-UrlInBrowser -Url $PanelUrl -Browser $b | Out-Null
        }
        "4" {
            $b = Select-BrowserInteractive
            $prefs = Save-Prefs -Consent "accepted" -Browser $b
            if (Start-GatewayProcess) {
                Install-ExtensionWizard -Browser $b -ForceGuide | Out-Null
            }
        }
        "5" {
            $prefs = Show-FirstRunConsent
            if ($prefs.consent -eq "accepted" -and (Start-GatewayProcess)) {
                Install-ExtensionWizard -Browser $prefs.browser | Out-Null
            }
        }
        "6" {
            Show-StatusSummary
        }
        "7" {
            $logFile = Join-Path $DataDir "gateway.log"
            if (Test-Path $logFile) {
                Write-Host ""
                Write-Host "─── 最近 40 行后端日志 ($logFile) ───" -ForegroundColor Cyan
                Get-Content $logFile -Tail 40 -Encoding UTF8
                Write-Host "────────────────────────────────────────────────────────────" -ForegroundColor Cyan
            } else {
                Write-Tag "提示" "尚未生成日志文件 $logFile" Yellow
            }
        }
        "8" {
            Stop-GatewayProcess
        }
        "9" {
            Start-GatewayProcess -ForceRestart | Out-Null
        }
        "10" {
            Invoke-CheckAndUpdate
        }
        "11" {
            Invoke-ToggleDirectRotate
        }
        "12" {
            Invoke-StorageCleanupMenu
        }
        "13" {
            Invoke-ToggleAutostart
        }
        "0" {
            Stop-GatewayProcess
            exit 0
        }
        default {
            Write-Tag "!!" "无效选项: $choice" Yellow
        }
    }
}
