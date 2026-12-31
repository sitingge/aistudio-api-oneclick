#Requires -Version 5.1
<#
.SYNOPSIS
    一键包专用环境安装：只建 .venv + 装 Python 依赖（不碰 Go/Zig）。
.DESCRIPTION
    由 start.bat 在检测不到完整 .venv 时自动调用；也可手动运行。
    1. 优先选用预编译 wheel 最稳的 Python 3.11 ~ 3.13；
    2. 若本机只有 Python 3.14+（如 3.15）或未安装 Python，自动通过 uv 拉取独立 Python 3.12 建 .venv，避免触发 pydantic-core Rust 编译失败；
    3. 已完整就绪时自动跳过，避免重复安装；安装失败时自动清理半成品 .venv。
#>
[CmdletBinding()]
param(
    [string]$Mirror = "https://pypi.tuna.tsinghua.edu.cn/simple",
    [switch]$Force
)

$ErrorActionPreference = "Continue"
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
$Root = [System.IO.Path]::GetFullPath("$ScriptDir\..")
Set-Location $Root

Write-Host "[setup] 项目目录: $Root"

$VenvDir = Join-Path $Root ".venv"
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
$CoreCheckCode = "import fastapi, httpx, pydantic, yaml, uvicorn, dotenv, tzdata, multipart; print('deps ok')"

function Test-VenvHealthy {
    if (-not (Test-Path $VenvPy)) { return $false }
    try {
        $out = & $VenvPy -c $CoreCheckCode 2>$null
        return ($LASTEXITCODE -eq 0 -and ($out -join " ") -match "deps ok")
    } catch {
        return $false
    }
}

function Test-VenvPythonRunnable {
    if (-not (Test-Path $VenvPy)) { return $false }
    try {
        & $VenvPy -c "import sys; sys.exit(0 if (3, 11) <= sys.version_info[:2] < (3, 14) else 1)" 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

if (-not $Force -and (Test-VenvHealthy)) {
    Write-Host "[setup] 检测到 .venv 依赖已完整就绪，无需重复安装。" -ForegroundColor Green
    exit 0
}

function Sync-UvPath {
    $extra = @(
        "$env:USERPROFILE\.local\bin",
        "$env:USERPROFILE\.cargo\bin",
        "$env:LOCALAPPDATA\uv"
    )
    foreach ($d in $extra) {
        if ($d -and (Test-Path $d) -and ($env:Path -notlike "*$d*")) {
            $env:Path = "$d;$env:Path"
        }
    }
}

function Ensure-SystemProxyEnv {
    foreach ($var in @("AISTUDIO_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")) {
        $v = [System.Environment]::GetEnvironmentVariable($var)
        if (-not [string]::IsNullOrWhiteSpace($v)) { return }
    }
    try {
        $reg = Get-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings" -ErrorAction SilentlyContinue
        if ($reg -and $reg.ProxyEnable -eq 1 -and -not [string]::IsNullOrWhiteSpace($reg.ProxyServer)) {
            $raw = ([string]$reg.ProxyServer).Trim()
            $proxyUrl = if ($raw -match "^https?://") { $raw }
                elseif ($raw -match "https?=([^;]+)") { "http://" + $matches[1] }
                else { "http://" + $raw }
            $env:HTTPS_PROXY = $proxyUrl
            $env:HTTP_PROXY = $proxyUrl
        }
    } catch {}
}

function Find-PreferredPython {
    # 1. 优先通过 py launcher 查找 3.13 / 3.12 / 3.11（均提供稳定预编译 wheel）
    $pyCmd = Get-Command "py" -ErrorAction SilentlyContinue
    if ($pyCmd) {
        foreach ($ver in @("-3.13", "-3.12", "-3.11")) {
            try {
                $exe = (& py $ver -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1)
                if ($LASTEXITCODE -eq 0 -and $exe -and (Test-Path $exe.Trim())) {
                    return @{ Exe = $exe.Trim(); Preferred = $true }
                }
            } catch {}
        }
    }

    # 2. 检查 PATH 中的 python / python3 是否为 3.11 ~ 3.13
    foreach ($cand in @("python", "python3")) {
        $cmd = Get-Command $cand -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        try {
            $exe = (& $cmd.Source -c "import sys; sys.exit(0 if (3, 11) <= sys.version_info[:2] < (3, 14) else 1)" 2>$null)
            if ($LASTEXITCODE -eq 0) {
                return @{ Exe = $cmd.Source; Preferred = $true }
            }
        } catch {}
    }

    # 3. 检查本机已有 uv 缓存里的独立 Python 3.12 / 3.13 / 3.11
    foreach ($uvPyRoot in @("$env:APPDATA\uv\python", "$env:LOCALAPPDATA\uv\python")) {
        if (-not (Test-Path $uvPyRoot)) { continue }
        $dirs = Get-ChildItem $uvPyRoot -Directory -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -match "^cpython-3\.(12|13|11)\." } |
            Sort-Object Name -Descending
        foreach ($d in $dirs) {
            $candExe = Join-Path $d.FullName "python.exe"
            if (Test-Path $candExe) {
                return @{ Exe = $candExe; Preferred = $true }
            }
        }
    }

    # 4. 记录是否存在其他 3.14+ Python（如 3.15），作为最后兜底
    foreach ($cand in @("python", "py")) {
        $cmd = Get-Command $cand -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        try {
            if ($cand -eq "py") {
                $exe = (& py -3 -c "import sys; print(sys.executable) if sys.version_info >= (3, 11) else sys.exit(1)" 2>$null | Select-Object -First 1)
            } else {
                $exe = (& $cmd.Source -c "import sys; print(sys.executable) if sys.version_info >= (3, 11) else sys.exit(1)" 2>$null | Select-Object -First 1)
            }
            if ($LASTEXITCODE -eq 0 -and $exe -and (Test-Path $exe.Trim())) {
                return @{ Exe = $exe.Trim(); Preferred = $false }
            }
        } catch {}
    }

    return $null
}

function Try-CreateVenvWithUv {
    Sync-UvPath
    Ensure-SystemProxyEnv
    if (-not (Get-Command "uv" -ErrorAction SilentlyContinue)) {
        Write-Host "[setup] 正在通过官方归档与 SHA-256 校验自动安装轻量工具 uv 以下载独立 Python 3.12..." -ForegroundColor Yellow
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
            $actual = (Get-FileHash -Path $zipPath -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
            if ($expectedRaw -match "^[0-9a-f]{64}$" -and $actual -eq $expectedRaw) {
                $extractDir = Join-Path $tmpDir "extracted"
                Expand-Archive -Path $zipPath -DestinationPath $extractDir -Force
                $uvExe = Get-ChildItem -Path $extractDir -Filter "uv.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
                if ($uvExe) {
                    $destBin = "$env:USERPROFILE\.local\bin"
                    New-Item -ItemType Directory -Path $destBin -Force | Out-Null
                    Copy-Item $uvExe.FullName (Join-Path $destBin "uv.exe") -Force
                    Sync-UvPath
                }
            }
        } catch {
        } finally {
            Remove-Item $tmpDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    if (-not (Get-Command "uv" -ErrorAction SilentlyContinue)) {
        return $false
    }
    Write-Host "[setup] 正在通过 uv 创建独立 Python 3.12 虚拟环境 .venv ..." -ForegroundColor Cyan
    & uv venv $VenvDir --python 3.12 --seed
    return ($LASTEXITCODE -eq 0 -and (Test-Path $VenvPy))
}

function Stop-ProjectVenvProcesses {
    $venvPrefix = ($VenvDir.TrimEnd('\') + '\').ToLowerInvariant()
    $stopped = 0
    try {
        $procs = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction SilentlyContinue
        foreach ($p in $procs) {
            $exe = [string]$p.ExecutablePath
            $cmd = [string]$p.CommandLine
            if (($exe -and $exe.ToLowerInvariant().StartsWith($venvPrefix)) -or ($cmd -and $cmd.ToLowerInvariant().Contains($venvPrefix))) {
                Write-Host "[setup] 检测到本项目旧进程正在占用 .venv (PID=$($p.ProcessId))，先停止以解除文件锁定..." -ForegroundColor Yellow
                Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
                $stopped++
            }
        }
    } catch {}
    if ($stopped -gt 0) {
        Start-Sleep -Milliseconds 800
    }
}

function Repair-CorruptSitePackages {
    $sitePkg = Join-Path $VenvDir "Lib\site-packages"
    if (-not (Test-Path $sitePkg)) { return }
    # 1. 清理 pip 中途中断遗留的 ~* 临时目录
    $tildeDirs = Get-ChildItem $sitePkg -Directory -Filter "~*" -ErrorAction SilentlyContinue
    foreach ($d in $tildeDirs) {
        try {
            Remove-Item $d.FullName -Recurse -Force -ErrorAction Stop
        } catch {}
    }
    # 2. 清理缺少 RECORD 或 METADATA 的损坏 *.dist-info（避免 pip 报 uninstall-no-record-file）
    $distInfos = Get-ChildItem $sitePkg -Directory -Filter "*.dist-info" -ErrorAction SilentlyContinue
    foreach ($di in $distInfos) {
        $hasRecord = Test-Path (Join-Path $di.FullName "RECORD")
        $hasMeta = Test-Path (Join-Path $di.FullName "METADATA")
        if (-not $hasRecord -or -not $hasMeta) {
            Write-Host "[setup] 检测到损坏的残留包元数据 ($($di.Name)，缺少 RECORD/METADATA)，正在清理..." -ForegroundColor Yellow
            try {
                Remove-Item $di.FullName -Recurse -Force -ErrorAction Stop
            } catch {}
        }
    }
}

function New-FreshVenv {
    $pyInfo = Find-PreferredPython
    if ($pyInfo -and $pyInfo.Preferred) {
        Write-Host "[setup] 使用兼容 Python: $($pyInfo.Exe)"
        Write-Host "[setup] 正在创建虚拟环境 .venv ..."
        & $pyInfo.Exe -m venv $VenvDir | Out-Host
        if ($LASTEXITCODE -eq 0 -and (Test-Path $VenvPy)) {
            return $true
        }
        Write-Host "[setup] 创建虚拟环境失败。" -ForegroundColor Red
        Remove-Item $VenvDir -Recurse -Force -ErrorAction SilentlyContinue
        return $false
    }
    if ($pyInfo) {
        Write-Host "[setup] 检测到本机 Python ($($pyInfo.Exe)) 为 3.14+ 新版，部分依赖易缺少预编译 wheel，优先拉取独立 Python 3.12..." -ForegroundColor Yellow
    } else {
        Write-Host "[setup] 未检测到 Python 3.11-3.13，尝试自动通过 uv 拉取独立 Python 3.12..." -ForegroundColor Yellow
    }
    if (Try-CreateVenvWithUv) {
        return $true
    }
    if ($pyInfo) {
        Write-Host "[setup] uv 拉取失败，回退使用本机 Python: $($pyInfo.Exe)" -ForegroundColor Yellow
        & $pyInfo.Exe -m venv $VenvDir | Out-Host
        if ($LASTEXITCODE -eq 0 -and (Test-Path $VenvPy)) {
            return $true
        }
        Remove-Item $VenvDir -Recurse -Force -ErrorAction SilentlyContinue
        return $false
    }
    Write-Host ""
    Write-Host "[setup] 未找到兼容的 Python 3.11 ~ 3.13，且自动拉取失败。" -ForegroundColor Red
    Write-Host "        请安装 Python 3.12（安装时勾选 Add python.exe to PATH）：" -ForegroundColor Yellow
    Write-Host "        https://www.python.org/downloads/windows/" -ForegroundColor Cyan
    Write-Host "        装好后重新双击 start.bat 即可。" -ForegroundColor Yellow
    return $false
}

function Install-VenvRequirements {
    param([switch]$IgnoreInstalled)
    Ensure-SystemProxyEnv
    & $VenvPy -m pip --version 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        & $VenvPy -m ensurepip 2>$null | Out-Null
    }
    $extraArgs = @("--no-cache-dir", "--prefer-binary", "-r", (Join-Path $Root "requirements.txt"), "--disable-pip-version-check")
    if ($IgnoreInstalled) {
        $extraArgs = @("--ignore-installed") + $extraArgs
    }
    & $VenvPy -m pip install @extraArgs -i $Mirror | Out-Host
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        Write-Host "[setup] 镜像安装失败，改用官方 PyPI 重试..." -ForegroundColor Yellow
        & $VenvPy -m pip install @extraArgs | Out-Host
        $exitCode = $LASTEXITCODE
    }
    return ($exitCode -eq 0)
}

$createdFreshVenv = $false

# 修复或重建 .venv 前，先停止占用本目录 .venv 文件的旧进程（避免 WinError 5 拒绝访问）
if (Test-Path $VenvDir) {
    Stop-ProjectVenvProcesses
}

# 若已有 .venv 但无法运行或属于易踩坑的 Python 3.14+/损坏半成品，先清理再重建
if ((Test-Path $VenvDir) -and ($Force -or -not (Test-VenvPythonRunnable))) {
    Write-Host "[setup] 检测到现有 .venv 不完整、已移动或 Python 版本过高，正在清理重建..." -ForegroundColor Yellow
    Remove-Item $VenvDir -Recurse -Force -ErrorAction SilentlyContinue
}

if (-not (Test-Path $VenvPy)) {
    if (-not (New-FreshVenv)) {
        exit 1
    }
    $createdFreshVenv = $true
} else {
    Repair-CorruptSitePackages
}

Write-Host "[setup] 正在安装依赖（首次约 1-2 分钟，优先使用清华镜像预编译包）..."
$installOk = Install-VenvRequirements
if (-not $installOk -and -not $createdFreshVenv) {
    Write-Host "[setup] 在现有 .venv 上修复依赖失败，正在清理损坏的 .venv 并全新重建一次..." -ForegroundColor Yellow
    Stop-ProjectVenvProcesses
    Remove-Item $VenvDir -Recurse -Force -ErrorAction SilentlyContinue
    if (New-FreshVenv) {
        $createdFreshVenv = $true
        $installOk = Install-VenvRequirements
    }
}
if (-not $installOk) {
    Write-Host "[setup] 依赖安装失败，请检查网络或代理。" -ForegroundColor Red
    if ($createdFreshVenv) {
        Write-Host "[setup] 正在清理未安装完成的半成品 .venv，避免下次误判已就绪..." -ForegroundColor Yellow
        Remove-Item $VenvDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    exit 1
}

Write-Host "[setup] 校验运行时依赖..."
if (-not (Test-VenvHealthy)) {
    Write-Host "[setup] 依赖自检失败。" -ForegroundColor Red
    if ($createdFreshVenv) {
        Remove-Item $VenvDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    exit 1
}
Write-Host "[setup] 完成!" -ForegroundColor Green
exit 0
