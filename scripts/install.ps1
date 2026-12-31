# Requires -Version 5.1
<#
.SYNOPSIS
    Windows 一键全自动安装与编译脚本 (Python + uv + Go + Zig + waa-signer.exe)
#>
[CmdletBinding()]
param(
    [string]$Proxy = "",
    [switch]$Start,
    [switch]$ForceDeps,
    [switch]$KeepDeps,
    [int]$Port = 8080
)

$ErrorActionPreference = "Continue"

try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

$ScriptDir = if (-not [string]::IsNullOrWhiteSpace($PSScriptRoot)) { $PSScriptRoot } else { (Get-Location).Path }
$ProjectRoot = [System.IO.Path]::GetFullPath("$ScriptDir\..")
Set-Location $ProjectRoot

$probeFile = Join-Path $ProjectRoot ".write_probe.tmp"
try {
    [System.IO.File]::WriteAllText($probeFile, "ok")
    Remove-Item $probeFile -Force -ErrorAction SilentlyContinue
} catch {
    Write-Host "错误: 当前目录无写入权限 ($ProjectRoot)。" -ForegroundColor Red
    Write-Host "请右键 install.bat 选择「以管理员身份运行」，或将项目移至非系统保护目录（如 D:\aistudio-api）后重试。" -ForegroundColor Yellow
    exit 1
}

Write-Host ""
Write-Host "==================================================================" -ForegroundColor Cyan
Write-Host "  aistudio-api Windows 一键安装与本地签名引擎构建" -ForegroundColor Cyan
Write-Host "==================================================================" -ForegroundColor Cyan
Write-Host ""

Write-Host "[1/3] 初始化 Python 与依赖环境..." -ForegroundColor Cyan
$setupArgs = @{}
if (-not [string]::IsNullOrWhiteSpace($Proxy)) {
    $setupArgs['Proxy'] = $Proxy
}
& "$ScriptDir\setup-env.ps1" @setupArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host ""
Write-Host "[2/3] 构建本地 WAA IPC 签名引擎 (waa-signer.exe)..." -ForegroundColor Cyan
$buildArgs = @{}
if (-not [string]::IsNullOrWhiteSpace($Proxy)) {
    $buildArgs['Proxy'] = $Proxy
}
if ($ForceDeps) {
    $buildArgs['ForceDownload'] = $true
}
$depsRoot = Join-Path $ProjectRoot "waa-signer\.deps"
$buildCache = Join-Path $depsRoot "_build_cache"
$lockFile = Join-Path $depsRoot ".building.lock"
$ownedMarker = Join-Path $depsRoot ".aistudio_owned_deps"
$prevGoCache = $env:GOCACHE
$prevZigGlobal = $env:ZIG_GLOBAL_CACHE_DIR
$prevZigLocal = $env:ZIG_LOCAL_CACHE_DIR
$prevGoPath = $env:GOPATH
$prevGoModCache = $env:GOMODCACHE
$prevGoTmpDir = $env:GOTMPDIR
$prevGoEnv = $env:GOENV
$prevGoTelemetry = $env:GOTELEMETRY
try {
    New-Item -ItemType Directory -Path "$buildCache\go-build","$buildCache\gopath","$buildCache\gomod","$buildCache\gotmp","$buildCache\zig-global","$buildCache\zig-local" -Force | Out-Null
    $nowUnix = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    [System.IO.File]::WriteAllText($ownedMarker, "project=$ProjectRoot`nts=$nowUnix`n", [System.Text.UTF8Encoding]::new($false))
    [System.IO.File]::WriteAllText($lockFile, "pid=$PID`nts=$nowUnix`n", [System.Text.UTF8Encoding]::new($false))
    # 强制将本项目编译期 Go/Zig 缓存与配置全部隔离在项目私有 waa-signer\.deps\_build_cache，绝不污染或破坏用户自有 Go/Zig 环境
    $env:GOCACHE = "$buildCache\go-build"
    $env:GOPATH = "$buildCache\gopath"
    $env:GOMODCACHE = "$buildCache\gomod"
    $env:GOTMPDIR = "$buildCache\gotmp"
    $env:GOENV = "$buildCache\goenv"
    $env:GOTELEMETRY = "off"
    $env:ZIG_GLOBAL_CACHE_DIR = "$buildCache\zig-global"
    $env:ZIG_LOCAL_CACHE_DIR = "$buildCache\zig-local"
    & "$ProjectRoot\waa-signer\build.ps1" @buildArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} finally {
    Remove-Item -Path $lockFile -Force -ErrorAction SilentlyContinue
    if ($null -eq $prevGoCache) { Remove-Item Env:GOCACHE -ErrorAction SilentlyContinue } else { $env:GOCACHE = $prevGoCache }
    if ($null -eq $prevZigGlobal) { Remove-Item Env:ZIG_GLOBAL_CACHE_DIR -ErrorAction SilentlyContinue } else { $env:ZIG_GLOBAL_CACHE_DIR = $prevZigGlobal }
    if ($null -eq $prevZigLocal) { Remove-Item Env:ZIG_LOCAL_CACHE_DIR -ErrorAction SilentlyContinue } else { $env:ZIG_LOCAL_CACHE_DIR = $prevZigLocal }
    if ($null -eq $prevGoPath) { Remove-Item Env:GOPATH -ErrorAction SilentlyContinue } else { $env:GOPATH = $prevGoPath }
    if ($null -eq $prevGoModCache) { Remove-Item Env:GOMODCACHE -ErrorAction SilentlyContinue } else { $env:GOMODCACHE = $prevGoModCache }
    if ($null -eq $prevGoTmpDir) { Remove-Item Env:GOTMPDIR -ErrorAction SilentlyContinue } else { $env:GOTMPDIR = $prevGoTmpDir }
    if ($null -eq $prevGoEnv) { Remove-Item Env:GOENV -ErrorAction SilentlyContinue } else { $env:GOENV = $prevGoEnv }
    if ($null -eq $prevGoTelemetry) { Remove-Item Env:GOTELEMETRY -ErrorAction SilentlyContinue } else { $env:GOTELEMETRY = $prevGoTelemetry }
}

function Remove-DirectorySafeNoFollow([string]$DirPath) {
    if (-not (Test-Path -LiteralPath $DirPath)) { return }
    $rootDi = [System.IO.DirectoryInfo]::new($DirPath)
    if ($rootDi.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { return }
    $stack = New-Object 'System.Collections.Generic.Stack[System.IO.DirectoryInfo]'
    $dirsToRemove = New-Object 'System.Collections.Generic.List[System.IO.DirectoryInfo]'
    $stack.Push($rootDi)
    while ($stack.Count -gt 0) {
        $cur = $stack.Pop()
        $dirsToRemove.Add($cur)
        try {
            foreach ($fi in $cur.GetFiles()) {
                if ($fi.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { continue }
                try {
                    if ($fi.IsReadOnly) { $fi.IsReadOnly = $false }
                    $fi.Delete()
                } catch {}
            }
            foreach ($sub in $cur.GetDirectories()) {
                if ($sub.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { continue }
                $stack.Push($sub)
            }
        } catch {}
    }
    for ($i = $dirsToRemove.Count - 1; $i -ge 0; $i--) {
        $d = $dirsToRemove[$i]
        try {
            $d.Attributes = $d.Attributes -band (-bnot [System.IO.FileAttributes]::ReadOnly)
            if (($d.GetFileSystemInfos()).Count -eq 0) {
                $d.Delete($false)
            }
        } catch {}
    }
}

function Remove-OwnedBuildDeps([string]$DepsPath) {
    if (-not (Test-Path -LiteralPath $DepsPath)) { return }
    $di = [System.IO.DirectoryInfo]::new($DepsPath)
    if ($di.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { return }
    $knownDirs = @("tools", "spidermonkey", "_build_cache", "cache", "zig")
    $knownFiles = @(".aistudio_owned_deps", ".building.lock", "_goproxy_probe.tmp")
    $keptAny = $false
    foreach ($entry in $di.GetFileSystemInfos()) {
        if ($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
            $keptAny = $true
            continue
        }
        $low = $entry.Name.ToLowerInvariant()
        if ($entry -is [System.IO.DirectoryInfo]) {
            if ($knownDirs -contains $low) {
                Remove-DirectorySafeNoFollow $entry.FullName
                if (Test-Path -LiteralPath $entry.FullName) { $keptAny = $true }
            } else {
                $keptAny = $true
            }
        } else {
            $isKnownFile = ($knownFiles -contains $low) -or $low.EndsWith(".tar.gz") -or $low.EndsWith(".tar.xz") -or $low.EndsWith(".zip") -or $low.EndsWith(".tmp")
            if ($isKnownFile) {
                try {
                    if ($entry.IsReadOnly) { $entry.IsReadOnly = $false }
                    $entry.Delete()
                } catch {
                    $keptAny = $true
                }
            } else {
                $keptAny = $true
            }
        }
    }
    if (-not $keptAny) {
        try {
            if (($di.GetFileSystemInfos()).Count -eq 0) {
                $di.Delete($false)
            }
        } catch {}
    }
}

$winSignerExe = Join-Path $ProjectRoot "waa-signer\bin\waa-signer.exe"
$winSignerReady = $false
if (Test-Path -LiteralPath $winSignerExe) {
    $exeItem = Get-Item -LiteralPath $winSignerExe -Force -ErrorAction SilentlyContinue
    if ($exeItem -and -not ($exeItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -and $exeItem.Length -ge 1024) {
        $winSignerReady = $true
    }
}
if (-not $KeepDeps -and $env:AISTUDIO_KEEP_BUILD_DEPS -ne "1" -and $winSignerReady -and (Test-Path -LiteralPath $depsRoot)) {
    Write-Host "[清理] 编译自检已通过，正在自动清理本项目私有 waa-signer\.deps 临时工具链与构建缓存（绝不触碰系统已装环境）..." -ForegroundColor Cyan
    Remove-OwnedBuildDeps $depsRoot
}

Write-Host ""
Write-Host "[3/3] 检查默认配置文件..." -ForegroundColor Cyan
if (-not (Test-Path "$ProjectRoot\config.yaml") -and (Test-Path "$ProjectRoot\defaults\config.yaml")) {
    Copy-Item "$ProjectRoot\defaults\config.yaml" "$ProjectRoot\config.yaml"
    Write-Host "已初始化默认配置: config.yaml" -ForegroundColor Green
}

Write-Host ""
Write-Host "==================================================================" -ForegroundColor Green
Write-Host "  安装与编译全部完成！" -ForegroundColor Green
Write-Host "  日常启动命令 (或直接双击 start.bat):" -ForegroundColor White
Write-Host "    .\start.bat" -ForegroundColor Cyan
Write-Host "  启动后浏览器访问管理面板: http://localhost:$Port" -ForegroundColor White
Write-Host "==================================================================" -ForegroundColor Green
Write-Host ""

if ($Start) {
    & uv run --no-sync python main.py server --port $Port
}
