@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title 关闭静默浏览器刷新（服务继续跑）

echo ==================================================================
echo   关闭「静默浏览器刷新」并清理静默浏览器进程（不停服务）
echo ==================================================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -Command "$root = [System.IO.Path]::GetFullPath('%~dp0').TrimEnd('\'); $port = 8080; $pwd = $env:AISTUDIO_WEB_PASSWORD; if (-not $pwd) { $pwd = $env:AISTUDIO_ADMIN_PASSWORD }; if (Test-Path (Join-Path $root '.env')) { foreach ($ln in (Get-Content (Join-Path $root '.env') -ErrorAction SilentlyContinue)) { if ($ln -match '^\s*AISTUDIO_PORT\s*=\s*(\d+)') { $port = [int]$Matches[1] }; if (-not $pwd -and $ln -match '^\s*AISTUDIO_(?:WEB|ADMIN)_PASSWORD\s*=\s*(.+)$') { $pwd = $Matches[1].Trim().Trim('\"').Trim(\"'\") } } }; if ($env:AISTUDIO_PORT -match '^\d+$') { $port = [int]$env:AISTUDIO_PORT }; $cfgYaml = if ($env:AISTUDIO_CONFIG_FILE) { $env:AISTUDIO_CONFIG_FILE } else { Join-Path $root 'config.yaml' }; if (($port -eq 8080) -and (-not ($env:AISTUDIO_PORT -match '^\d+$')) -and (Test-Path $cfgYaml)) { $inSrv = $false; foreach ($ln in (Get-Content $cfgYaml -Encoding UTF8 -ErrorAction SilentlyContinue)) { if ($ln -match '^\s*server\s*:\s*(#.*)?$') { $inSrv = $true; continue }; if ($inSrv) { if ($ln -match '^\S') { $inSrv = $false; continue }; if ($ln -match '^\s+port\s*:\s*(\d+)') { $port = [int]$Matches[1]; break } } } }; $overridePath = Join-Path $root 'data\keepalive_override.json'; $dataDir = Split-Path -Parent $overridePath; if (-not (Test-Path $dataDir)) { New-Item -ItemType Directory -Path $dataDir -Force | Out-Null }; $cfg = @{}; if (Test-Path $overridePath) { try { $raw = Get-Content $overridePath -Raw -Encoding UTF8 | ConvertFrom-Json; foreach ($prop in $raw.PSObject.Properties) { $cfg[$prop.Name] = $prop.Value } } catch {} }; $cfg['browser_mode'] = 'off'; [System.IO.File]::WriteAllText($overridePath, (($cfg | ConvertTo-Json -Depth 5) + [Environment]::NewLine), [System.Text.UTF8Encoding]::new($false)); Write-Host '[配置] 已将 data\keepalive_override.json 的 browser_mode 写入为 off' -ForegroundColor Green; [System.Net.WebRequest]::DefaultWebProxy = New-Object System.Net.WebProxy; $headers = @{}; if ($pwd) { $bytes = [System.Text.Encoding]::UTF8.GetBytes($pwd); $latin = [System.Text.Encoding]::GetEncoding('ISO-8859-1').GetString($bytes); $headers['Authorization'] = \"Bearer $latin\" }; $body = (@{ browser_mode = 'off' } | ConvertTo-Json -Compress); try { $r = Invoke-RestMethod -Method PUT \"http://127.0.0.1:$port/pool/cookies\" -ContentType 'application/json' -Headers $headers -Body $body -TimeoutSec 10; Write-Host ('[通知服务] 热更新成功: browser_mode = ' + $r.config.browser_mode) -ForegroundColor Green } catch { $code = $null; try { $code = [int]$_.Exception.Response.StatusCode } catch {}; if ($code -eq 401) { Write-Host '[提示] 服务开启了后台密码，本地配置文件已成功改为 off（下次读取即生效）。' -ForegroundColor Yellow } else { Write-Host '[提示] 本地配置已改为 off（当前服务未运行或端口不可达，启动后即生效）。' -ForegroundColor Yellow } }; $brKilled = 0; foreach ($p in (Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)) { if ($p.Name -in @('msedge.exe','chrome.exe','firefox.exe')) { $cmd = [string]$p.CommandLine; if ($cmd -and ($cmd.IndexOf('browser_profiles', [System.StringComparison]::OrdinalIgnoreCase) -ge 0)) { cmd /c \"taskkill /PID $($p.ProcessId) /T /F >nul 2>&1\"; $brKilled++ } } }; if ($brKilled -gt 0) { Write-Host \"[清理] 已关闭 $brKilled 个静默刷新浏览器进程。\" -ForegroundColor Green } else { Write-Host '[提示] 当前没有运行中的静默刷新浏览器进程。' -ForegroundColor Gray }"

echo.
echo 说明：
echo   - 服务仍在运行，客户端照常调用，Cookie 同步照常工作
echo   - 静默浏览器刷新已关闭并清理；如需恢复可在控制台「Cookie 同步与续期」中重新开启
echo.
pause
