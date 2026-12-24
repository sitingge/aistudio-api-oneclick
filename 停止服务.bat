@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title 停止 aistudio-api 服务

echo ==================================================================
echo   停止 aistudio-api 号池网关与后台进程
echo ==================================================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -Command "$root = [System.IO.Path]::GetFullPath('%~dp0').TrimEnd('\'); $port = 0; if ($env:AISTUDIO_PORT -match '^\d+$') { $port = [int]$env:AISTUDIO_PORT }; if ($port -le 0 -and (Test-Path (Join-Path $root '.env'))) { foreach ($ln in (Get-Content (Join-Path $root '.env') -ErrorAction SilentlyContinue)) { if ($ln -match '^\s*AISTUDIO_PORT\s*=\s*(\d+)') { $port = [int]$Matches[1]; break } } }; $cfgYaml = if ($env:AISTUDIO_CONFIG_FILE) { $env:AISTUDIO_CONFIG_FILE } else { Join-Path $root 'config.yaml' }; if ($port -le 0 -and (Test-Path $cfgYaml)) { $inSrv = $false; foreach ($ln in (Get-Content $cfgYaml -Encoding UTF8 -ErrorAction SilentlyContinue)) { if ($ln -match '^\s*server\s*:\s*(#.*)?$') { $inSrv = $true; continue }; if ($inSrv) { if ($ln -match '^\S') { $inSrv = $false; continue }; if ($ln -match '^\s+port\s*:\s*(\d+)') { $port = [int]$Matches[1]; break } } } }; if ($port -le 0) { $port = 8080 }; $stoppedPort = 0; $pids = @(); try { $conns = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue; if ($conns) { $pids = $conns | Select-Object -ExpandProperty OwningProcess -Unique } } catch {}; if (-not $pids) { $netOut = netstat -ano | Select-String -Pattern (\":$port\s+.*LISTENING\s+(\d+)\"); foreach ($m in $netOut) { if ($m.Matches.Count -gt 0) { $pids += [int]$m.Matches[0].Groups[1].Value } }; $pids = $pids | Select-Object -Unique }; foreach ($procId in $pids) { if ($procId -gt 4) { Write-Host \"[停止] 监听端口 $port 的服务进程 PID=$procId\" -ForegroundColor Yellow; cmd /c \"taskkill /PID $procId /T /F >nul 2>&1\"; $stoppedPort++ } }; if ($stoppedPort -eq 0) { Write-Host \"[提示] 未发现监听端口 $port 的服务进程，可能已停止。\" -ForegroundColor Gray }; $signerKilled = 0; $procs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue; foreach ($p in $procs) { $exe = [string]$p.ExecutablePath; $cmd = [string]$p.CommandLine; if (($p.Name -ieq 'waa-signer.exe') -and ($exe.StartsWith($root, [System.StringComparison]::OrdinalIgnoreCase) -or $cmd.IndexOf($root, [System.StringComparison]::OrdinalIgnoreCase) -ge 0)) { cmd /c \"taskkill /PID $($p.ProcessId) /T /F >nul 2>&1\"; $signerKilled++ } }; if ($signerKilled -gt 0) { Write-Host \"[清理] 已结束 $signerKilled 个残留 waa-signer.exe 进程。\" -ForegroundColor Yellow }; $brKilled = 0; foreach ($p in $procs) { if ($p.Name -in @('msedge.exe','chrome.exe','firefox.exe')) { $cmd = [string]$p.CommandLine; if ($cmd -and ($cmd.IndexOf('browser_profiles', [System.StringComparison]::OrdinalIgnoreCase) -ge 0)) { cmd /c \"taskkill /PID $($p.ProcessId) /T /F >nul 2>&1\"; $brKilled++ } } }; if ($brKilled -eq 0) { Write-Host '[提示] 没有残留的静默刷新浏览器进程。' -ForegroundColor Gray } else { Write-Host \"[清理] 已结束 $brKilled 个静默刷新浏览器进程。\" -ForegroundColor Yellow }"

echo.
echo 已停止。若你之前是用 start.bat 的窗口启动的，那个窗口也可以直接关掉。
echo.
pause
