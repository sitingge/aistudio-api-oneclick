#Requires -Version 5.1
<#
.SYNOPSIS
    国内网络环境下的 WAA 签名器离线编译脚本（绕开 ziglang.org 的限速）。
.DESCRIPTION
    1. 通过 gh-proxy.com 镜像下载 SpiderMonkey 静态库（GitHub Releases 加速）；
    2. 通过同一镜像下载 llvm-mingw 工具链（替代 Zig 作为 cgo 的 C/C++ 编译器）；
    3. 复用仓库自带 waa-signer/build.ps1 完成 CGO 编译。
    产物：waa-signer\bin\waa-signer.exe
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\build-signer-offline.ps1
#>
[CmdletBinding()]
param(
    [string]$Mirror = "https://gh-proxy.com/",
    [string]$LLVMVersion = "20261117",
    [string]$SMVersion = "",
    [switch]$AllowUnverified
)

$ErrorActionPreference = "Continue"
$ScriptDir = if (-not [string]::IsNullOrWhiteSpace($PSScriptRoot)) { $PSScriptRoot } else { (Get-Location).Path }
$Root = [System.IO.Path]::GetFullPath("$ScriptDir\..")
$SignerDir = Join-Path $Root "waa-signer"
$DepsRoot = Join-Path $SignerDir ".deps"
$ToolsDir = Join-Path $DepsRoot "tools"
$DepsEnvFile = Join-Path $SignerDir "deps.env"
$DepsSmSha = ""

if (Test-Path $DepsEnvFile) {
    foreach ($rawLine in (Get-Content -Path $DepsEnvFile -Encoding UTF8)) {
        $line = $rawLine.Trim()
        if ([string]::IsNullOrWhiteSpace($line) -or $line.StartsWith("#")) { continue }
        $eqIdx = $line.IndexOf("=")
        if ($eqIdx -lt 1) { continue }
        $key = $line.Substring(0, $eqIdx).Trim()
        $val = $line.Substring($eqIdx + 1).Trim().Trim('"').Trim("'")
        if ($key -eq "SM_VERSION" -and [string]::IsNullOrWhiteSpace($SMVersion) -and -not [string]::IsNullOrWhiteSpace($val)) {
            $SMVersion = $val
        } elseif ($key -eq "SM_SHA256_WINDOWS_AMD64" -and -not [string]::IsNullOrWhiteSpace($val)) {
            $DepsSmSha = $val.ToLowerInvariant()
        }
    }
}
if ([string]::IsNullOrWhiteSpace($SMVersion)) {
    $SMVersion = "v159.0-aistudio2api.4"
}

$SmTarball = "spidermonkey-$SMVersion-windows-amd64.tar.gz"
$SmPath = Join-Path $DepsRoot $SmTarball
$LlvmZip = "llvm-mingw-$LLVMVersion-ucrt-x86_64.zip"
$LlvmPath = Join-Path $ToolsDir $LlvmZip
$LlvmDir = Join-Path $ToolsDir "llvm-mingw"
$ExePath = Join-Path $SignerDir "bin\waa-signer.exe"

# GitHub 官方公布的 SHA-256；镜像站下载的文件必须与之一致才会使用
$KnownSha256 = @{
    "spidermonkey-v152.0.4-aistudio2api.1-windows-amd64.tar.gz" = "942a3b57b202f899d799cac678b7471d01d0b34714070f0810c18fca37ffd721"
    "spidermonkey-v159.0-aistudio2api.4-windows-amd64.tar.gz"   = "551b4e0e50e50611b462856864810f328aadf5f4c864b4844c13161044f1317d"
    "llvm-mingw-20261117-ucrt-x86_64.zip"                       = "4d002e330a0f703625aa5ccbc37e96f8f824413e163bfc7336774aabd2c3a412"
}
if (-not [string]::IsNullOrWhiteSpace($DepsSmSha)) {
    $KnownSha256[$SmTarball] = $DepsSmSha
}

New-Item -ItemType Directory -Path $ToolsDir -Force | Out-Null

function Test-FileSha256([string]$Path, [string]$Expected) {
    if ([string]::IsNullOrWhiteSpace($Expected)) {
        if ($AllowUnverified) {
            Write-Host ">>> 警告: 缺少官方 SHA-256 摘要，因传入 -AllowUnverified 跳过校验: $Path" -ForegroundColor Yellow
            return $true
        }
        Write-Host ">>> 错误: 缺少官方 SHA-256 摘要，默认拒绝未校验文件: $Path（可补齐 deps.env 或传入 -AllowUnverified）" -ForegroundColor Red
        return $false
    }
    $normExpected = $Expected.Trim().ToLowerInvariant()
    $stream = $null
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $stream = [System.IO.File]::OpenRead($Path)
        $actual = ([System.BitConverter]::ToString($sha.ComputeHash($stream)) -replace "-", "").ToLowerInvariant()
    } finally {
        if ($stream) { $stream.Dispose() }
        $sha.Dispose()
    }
    if ($actual -eq $normExpected) { return $true }
    Write-Host ">>> SHA-256 与官方不一致，已丢弃: $Path" -ForegroundColor Yellow
    return $false
}

function Get-File([string]$OfficialUrl, [string]$OutFile, [long]$MinBytes) {
    $expected = [string]$KnownSha256[(Split-Path -Leaf $OutFile)]
    if ((Test-Path $OutFile) -and (Get-Item $OutFile).Length -ge $MinBytes) {
        if (Test-FileSha256 $OutFile $expected) {
            Write-Host ">>> 已存在且校验通过，跳过下载: $OutFile" -ForegroundColor Green
            return $true
        }
        Remove-Item $OutFile -Force -ErrorAction SilentlyContinue
    }
    $candidates = @($OfficialUrl)
    if (-not [string]::IsNullOrWhiteSpace($expected)) {
        $candidates = @("$Mirror$OfficialUrl", "https://ghfast.top/$OfficialUrl", "https://ghproxy.net/$OfficialUrl", $OfficialUrl)
    } else {
        Write-Host ">>> 该版本没有内置官方校验值，只从 GitHub 官方地址下载" -ForegroundColor Yellow
    }
    foreach ($candidate in $candidates) {
        Write-Host ">>> 下载: $candidate" -ForegroundColor Cyan
        & curl.exe -sS -L --retry 20 --retry-all-errors --retry-delay 2 --connect-timeout 15 --max-time 1800 -o $OutFile $candidate
        if ((Test-Path $OutFile) -and (Get-Item $OutFile).Length -ge $MinBytes -and (Test-FileSha256 $OutFile $expected)) { return $true }
        Remove-Item $OutFile -Force -ErrorAction SilentlyContinue
    }
    return $false
}

$smUrl = "https://github.com/Mag1cFall/firefox/releases/download/$SMVersion/$SmTarball"
if (-not (Get-File $smUrl $SmPath 10000000)) {
    Write-Host "错误: SpiderMonkey 静态库下载失败，请手动下载后放到: $SmPath" -ForegroundColor Red
    exit 1
}

$llvmUrl = "https://github.com/mstorsjo/llvm-mingw/releases/download/$LLVMVersion/$LlvmZip"
if (-not (Test-Path "$LlvmDir\bin\x86_64-w64-mingw32-clang.exe")) {
    if (-not (Get-File $llvmUrl $LlvmPath 100000000)) {
        Write-Host "错误: llvm-mingw 工具链下载失败，请手动下载后放到: $LlvmPath" -ForegroundColor Red
        exit 1
    }
    Write-Host ">>> 解压 llvm-mingw..." -ForegroundColor Cyan
    $tmp = Join-Path $ToolsDir "_llvm_tmp"
    if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
    New-Item -ItemType Directory -Path $tmp -Force | Out-Null
    Expand-Archive -Path $LlvmPath -DestinationPath $tmp -Force
    $inner = Get-ChildItem $tmp -Directory | Select-Object -First 1
    if (Test-Path $LlvmDir) { Remove-Item $LlvmDir -Recurse -Force }
    Move-Item $inner.FullName $LlvmDir -Force
    Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item $LlvmPath -Force -ErrorAction SilentlyContinue
}

if (-not (Test-Path "$LlvmDir\bin\x86_64-w64-mingw32-clang.exe")) {
    Write-Host "错误: llvm-mingw 解压后未找到 x86_64-w64-mingw32-clang.exe" -ForegroundColor Red
    exit 1
}

$env:Path = "$LlvmDir\bin;$env:Path"
Write-Host ">>> 使用编译器: $((Get-Command x86_64-w64-mingw32-clang).Source)" -ForegroundColor Green
Write-Host ">>> 开始编译 waa-signer.exe..." -ForegroundColor Cyan
$buildPsArgs = @("-LocalFile", $SmPath)
if ($AllowUnverified) { $buildPsArgs += "-AllowUnverified" }
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $SignerDir "build.ps1") @buildPsArgs
if ($LASTEXITCODE -ne 0) {
    Write-Host "错误: waa-signer 编译失败 (exit=$LASTEXITCODE)" -ForegroundColor Red
    exit $LASTEXITCODE
}
if (-not (Test-Path $ExePath)) {
    Write-Host "错误: 编译后未生成 $ExePath" -ForegroundColor Red
    exit 1
}
Write-Host ">>> 编译成功: $ExePath ($([math]::Round((Get-Item $ExePath).Length/1MB,1)) MB)" -ForegroundColor Green
