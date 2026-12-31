# Requires -Version 5.1
<#
.SYNOPSIS
    Windows Python + uv 环境高防御自动初始化脚本
.DESCRIPTION
    自动刷新 PATH、配置代理、安装 uv 与 Python 3.11+、清理异常 .venv 并执行 uv sync。
#>
[CmdletBinding()]
param(
    [string]$Proxy = ""
)

$ErrorActionPreference = "Continue"
if ([string]::IsNullOrWhiteSpace($env:UV_LINK_MODE)) { $env:UV_LINK_MODE = "copy" }

try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

try {
    [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12
    if ([System.Enum]::IsDefined([System.Net.SecurityProtocolType], "Tls13")) {
        [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.ServicePointManager]::SecurityProtocol -bor [System.Net.SecurityProtocolType]::Tls13
    }
} catch {}

$ScriptDir = if (-not [string]::IsNullOrWhiteSpace($PSScriptRoot)) { $PSScriptRoot } else { (Get-Location).Path }
$ProjectRoot = [System.IO.Path]::GetFullPath("$ScriptDir\..")
Set-Location $ProjectRoot

function Write-Step([string]$msg) { Write-Host "[setup-env] $msg" -ForegroundColor Cyan }
function Write-Ok([string]$msg)   { Write-Host "[setup-env] $msg" -ForegroundColor Green }
function Write-Warn([string]$msg) { Write-Host "[setup-env] $msg" -ForegroundColor Yellow }

function Sync-SessionPath {
    $machinePath = [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [System.Environment]::GetEnvironmentVariable("Path", "User")
    $extraDirs = @(
        "$env:USERPROFILE\.local\bin",
        "$env:USERPROFILE\.cargo\bin",
        "$env:LOCALAPPDATA\uv"
    )
    $parts = @()
    foreach ($d in $extraDirs) {
        if (-not [string]::IsNullOrWhiteSpace($d) -and (Test-Path $d)) { $parts += $d }
    }
    if ($env:Path) { $parts += ($env:Path -split ';') }
    if ($userPath) { $parts += ($userPath -split ';') }
    if ($machinePath) { $parts += ($machinePath -split ';') }
    $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    $unique = @()
    foreach ($p in $parts) {
        $trimmed = $p.Trim()
        if ($trimmed -and $seen.Add($trimmed)) { $unique += $trimmed }
    }
    $env:Path = ($unique -join ';')
}

function Test-HttpProxyConnect([string]$HostAddr, [int]$Port) {
    $tcp = $null
    try {
        $tcp = New-Object System.Net.Sockets.TcpClient
        $async = $tcp.BeginConnect($HostAddr, $Port, $null, $null)
        if (-not ($async.AsyncWaitHandle.WaitOne(150, $false) -and $tcp.Connected)) {
            return $false
        }
        $tcp.EndConnect($async)
        $stream = $tcp.GetStream()
        $stream.ReadTimeout = 500
        $stream.WriteTimeout = 500
        $reqBytes = [System.Text.Encoding]::ASCII.GetBytes("CONNECT www.google.com:443 HTTP/1.1`r`nHost: www.google.com:443`r`n`r`n")
        $stream.Write($reqBytes, 0, $reqBytes.Length)
        $buf = New-Object byte[] 256
        $n = $stream.Read($buf, 0, $buf.Length)
        if ($n -le 0) { return $false }
        $head = ([System.Text.Encoding]::ASCII.GetString($buf, 0, $n) -split "`r`n")[0]
        return ($head -match "^HTTP/1\.[01]\s+(200|407)\b")
    } catch {
        return $false
    } finally {
        if ($tcp) { $tcp.Close() }
    }
}

function Get-DetectedProxy([string]$explicit) {
    if (-not [string]::IsNullOrWhiteSpace($explicit)) { return $explicit.Trim() }
    foreach ($var in @("AISTUDIO_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")) {
        $val = [System.Environment]::GetEnvironmentVariable($var)
        if (-not [string]::IsNullOrWhiteSpace($val)) { return $val.Trim() }
    }
    $regExplicitlyOff = $false
    try {
        $reg = Get-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings" -ErrorAction SilentlyContinue
        if ($reg) {
            if ($reg.ProxyEnable -eq 1 -and -not [string]::IsNullOrWhiteSpace($reg.ProxyServer)) {
                $raw = ([string]$reg.ProxyServer).Trim()
                if ($raw -match "^https?://") { return $raw }
                if ($raw -match "https?=([^;]+)") { return "http://" + $matches[1] }
                return "http://" + $raw
            }
            if ($reg.ProxyEnable -eq 0) {
                $regExplicitlyOff = $true
            }
        }
    } catch {}
    if ($regExplicitlyOff) { return "" }
    foreach ($port in @(7890, 7897, 10808, 10809, 2080)) {
        if (Test-HttpProxyConnect "127.0.0.1" $port) {
            return "http://127.0.0.1:$port"
        }
    }
    return ""
}

function Install-UvVerifiedArchive {
    $uvVersion = if (-not [string]::IsNullOrWhiteSpace($env:AISTUDIO_UV_VERSION)) { $env:AISTUDIO_UV_VERSION.Trim() } else { "0.10.4" }
    $archiveName = "uv-x86_64-pc-windows-msvc.zip"
    $baseUrl = "https://github.com/astral-sh/uv/releases/download/$uvVersion/$archiveName"
    $shaUrl = "$baseUrl.sha256"
    $tmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("aistudio_uv_" + [System.Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $tmpDir -Force | Out-Null
    try {
        $zipPath = Join-Path $tmpDir $archiveName
        $shaPath = Join-Path $tmpDir "$archiveName.sha256"
        Invoke-WebRequest -Uri $baseUrl -OutFile $zipPath -TimeoutSec 60 -UseBasicParsing -ErrorAction Stop
        Invoke-WebRequest -Uri $shaUrl -OutFile $shaPath -TimeoutSec 20 -UseBasicParsing -ErrorAction Stop
        $expectedRaw = ((Get-Content $shaPath -Raw -ErrorAction Stop).Trim() -split "\s+")[0].ToLowerInvariant()
        if ($expectedRaw -notmatch "^[0-9a-f]{64}$") {
            Write-Warn "uv 官方 SHA-256 摘要格式异常，拒绝安装。"
            return $false
        }
        $actual = (Get-FileHash -Path $zipPath -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
        if ($actual -ne $expectedRaw) {
            Write-Warn "uv 归档 SHA-256 校验失败: 期望 $expectedRaw, 实际 $actual"
            return $false
        }
        $extractDir = Join-Path $tmpDir "extracted"
        Expand-Archive -Path $zipPath -DestinationPath $extractDir -Force
        $uvExe = Get-ChildItem -Path $extractDir -Filter "uv.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $uvExe) { return $false }
        $destBin = "$env:USERPROFILE\.local\bin"
        New-Item -ItemType Directory -Path $destBin -Force | Out-Null
        Copy-Item $uvExe.FullName (Join-Path $destBin "uv.exe") -Force
        $uvxExe = Get-ChildItem -Path $extractDir -Filter "uvx.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($uvxExe) { Copy-Item $uvxExe.FullName (Join-Path $destBin "uvx.exe") -Force }
        Sync-SessionPath
        return [bool](Get-Command "uv" -ErrorAction SilentlyContinue)
    } catch {
        return $false
    } finally {
        Remove-Item $tmpDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

Sync-SessionPath
$EffectiveProxy = Get-DetectedProxy $Proxy
if (-not [string]::IsNullOrWhiteSpace($EffectiveProxy)) {
    Write-Step "使用网络代理: $EffectiveProxy"
    if (-not [string]::IsNullOrWhiteSpace($Proxy) -or [string]::IsNullOrWhiteSpace($env:HTTPS_PROXY)) { $env:HTTPS_PROXY = $EffectiveProxy }
    if (-not [string]::IsNullOrWhiteSpace($Proxy) -or [string]::IsNullOrWhiteSpace($env:HTTP_PROXY)) { $env:HTTP_PROXY = $EffectiveProxy }
}

# 1. 移除误拷贝的 Termux 专用 uv.toml
$uvToml = "$ProjectRoot\uv.toml"
if ((Test-Path $uvToml) -and ((Get-Content $uvToml -Raw -ErrorAction SilentlyContinue) -match "termux-user-repository")) {
    Write-Warn "检测到残留的 Termux 专用 uv.toml，已自动删除。"
    Remove-Item $uvToml -Force -ErrorAction SilentlyContinue
}

# 2. 检查并自动安装 uv（固定版本官方归档 + SHA-256 校验，禁止无校验远端脚本直跑）
if (-not (Get-Command "uv" -ErrorAction SilentlyContinue)) {
    Write-Step "未检测到 uv，正在通过官方归档与 SHA-256 校验自动安装..."
    $uvInstalled = Install-UvVerifiedArchive
    if (-not $uvInstalled -and (Get-Command "winget" -ErrorAction SilentlyContinue)) {
        & winget install -e --id astral-sh.uv --accept-source-agreements --accept-package-agreements
        Sync-SessionPath
    }
}

if (-not (Get-Command "uv" -ErrorAction SilentlyContinue)) {
    Write-Host "错误: 自动安装 uv 失败。请手动通过 winget install --id astral-sh.uv 安装后重试。" -ForegroundColor Red
    exit 1
}
Write-Ok "检测到 $(uv --version)"

# 3. 确保兼容的 Python 3.11 ~ 3.13 可用（避免 3.14+/3.15 缺少预编译 wheel 触发源码编译失败）
$pyOk = $false
foreach ($cmd in @("python", "py")) {
    if (Get-Command $cmd -ErrorAction SilentlyContinue) {
        try {
            & $cmd -c "import sys; sys.exit(0 if (3, 11) <= sys.version_info[:2] < (3, 14) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) {
                $pyOk = $true
                break
            }
        } catch {}
    }
}
$uvPythonFlag = @()
if (-not $pyOk) {
    Write-Step "未检测到 Python 3.11~3.13，正在通过 uv 自动安装独立 Python 3.12..."
    & uv python install 3.12
    if ($LASTEXITCODE -ne 0) {
        Write-Host "错误: uv 安装 Python 3.12 失败。" -ForegroundColor Red
        exit 1
    }
    $uvPythonFlag = @("--python", "3.12")
}

# 4. 校验并修复异常 .venv
$venvPy = "$ProjectRoot\.venv\Scripts\python.exe"
if (Test-Path "$ProjectRoot\.venv") {
    $venvHealthy = $false
    if (Test-Path $venvPy) {
        try {
            & $venvPy -c "import sys; sys.exit(0 if (3, 11) <= sys.version_info[:2] < (3, 14) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) { $venvHealthy = $true }
        } catch {}
    }
    if (-not $venvHealthy) {
        Write-Warn "检测到现有 .venv 损坏或 Python 版本不兼容（需 3.11~3.13），正在清理重建..."
        Remove-Item "$ProjectRoot\.venv" -Recurse -Force
    } else {
        $sitePkg = "$ProjectRoot\.venv\Lib\site-packages"
        if (Test-Path $sitePkg) {
            Get-ChildItem $sitePkg -Directory -Filter "*.dist-info" -ErrorAction SilentlyContinue | ForEach-Object {
                if (-not (Test-Path (Join-Path $_.FullName "RECORD")) -or -not (Test-Path (Join-Path $_.FullName "METADATA"))) {
                    Write-Warn "清理缺少 RECORD/METADATA 的损坏包元数据: $($_.Name)"
                    Remove-Item $_.FullName -Recurse -Force -ErrorAction SilentlyContinue
                }
            }
        }
    }
}

# 5. 同步 Python 依赖（支持清华镜像回退，仅安装运行依赖并清理无用缓存）
Write-Step "正在同步 Python 依赖..."
& uv sync --no-dev @uvPythonFlag
if ($LASTEXITCODE -ne 0) {
    Write-Warn "官方 PyPI 同步失败，尝试使用清华 PyPI 镜像重试..."
    $env:UV_DEFAULT_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"
    & uv sync --no-dev @uvPythonFlag
    if ($LASTEXITCODE -ne 0) {
        Write-Host "错误: uv sync 安装依赖失败，请检查网络连接或代理配置。" -ForegroundColor Red
        exit $LASTEXITCODE
    }
}
& uv cache prune 2>$null | Out-Null

# 6. 运行时导入自检
Write-Step "正在校验 Python 核心运行时依赖..."
& uv run --no-sync python -c "import fastapi, httpx, pydantic, yaml, uvicorn, dotenv, tzdata, multipart"
if ($LASTEXITCODE -ne 0) {
    Write-Host "错误: Python 运行时依赖导入自检失败。" -ForegroundColor Red
    exit 1
}

Write-Ok "Windows Python 环境已全部就绪!"
