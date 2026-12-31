using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Net.Http;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

namespace AiStudioPgProxy {
    internal enum GatewayRunState {
        Stopped,
        PreparingEnvironment,
        Starting,
        Running,
        HotRestarting,
        Stopping,
        Crashed
    }

    internal sealed class GatewayEndpointConfig {
        public string Host { get; set; }
        public int Port { get; set; }

        public string LocalBaseUrl {
            get { return "http://127.0.0.1:" + Port.ToString(CultureInfo.InvariantCulture); }
        }

        public string HealthUrl {
            get { return LocalBaseUrl + "/health"; }
        }

        public string OpenAiEndpoint {
            get { return LocalBaseUrl + "/v1"; }
        }
    }

    internal static class GatewayConfigResolver {
        private static readonly Regex DotEnvPortRegex =
            new Regex(@"^\s*AISTUDIO_PORT\s*=\s*['""]?(\d+)['""]?\s*(?:#.*)?$", RegexOptions.Compiled);
        private static readonly Regex DotEnvHostRegex =
            new Regex(@"^\s*AISTUDIO_HOST\s*=\s*([^\s#]+)", RegexOptions.Compiled);
        private static readonly Regex YamlServerHeaderRegex =
            new Regex(@"^\s*server\s*:\s*(?:#.*)?$", RegexOptions.Compiled);
        private static readonly Regex YamlPortRegex =
            new Regex(@"^\s+port\s*:\s*['""]?(\d+)['""]?\s*(?:#.*)?$", RegexOptions.Compiled);
        private static readonly Regex YamlHostRegex =
            new Regex(@"^\s+host\s*:\s*([^\s#]+)", RegexOptions.Compiled);

        /// <summary>
        /// Resolves listen host and port with exact same precedence as scripts\launcher.ps1:
        /// 1. Environment AISTUDIO_PORT / AISTUDIO_HOST
        /// 2. &lt;AppRoot&gt;\.env
        /// 3. &lt;AppRoot&gt;\config.yaml (server: port / host)
        /// 4. Default 0.0.0.0 and 8080
        /// </summary>
        public static GatewayEndpointConfig Resolve(string appRoot) {
            int port = 0;
            string host = "";

            string envHost = Environment.GetEnvironmentVariable("AISTUDIO_HOST");
            if (!string.IsNullOrWhiteSpace(envHost)) {
                host = CleanHostToken(envHost);
            }

            string envPort = Environment.GetEnvironmentVariable("AISTUDIO_PORT");
            if (!string.IsNullOrWhiteSpace(envPort)) {
                int parsedEnvPort;
                if (int.TryParse(envPort.Trim(), NumberStyles.Integer, CultureInfo.InvariantCulture, out parsedEnvPort) &&
                    parsedEnvPort >= 1 && parsedEnvPort <= 65535) {
                    port = parsedEnvPort;
                }
            }

            string dotEnvPath = Path.Combine(appRoot, ".env");
            if ((port <= 0 || string.IsNullOrEmpty(host)) && File.Exists(dotEnvPath)) {
                try {
                    string[] lines = File.ReadAllLines(dotEnvPath, Encoding.UTF8);
                    for (int i = 0; i < lines.Length; i++) {
                        string ln = lines[i];
                        if (port <= 0) {
                            Match pm = DotEnvPortRegex.Match(ln);
                            if (pm.Success) {
                                int cand;
                                if (int.TryParse(pm.Groups[1].Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out cand) &&
                                    cand >= 1 && cand <= 65535) {
                                    port = cand;
                                }
                            }
                        }
                        if (string.IsNullOrEmpty(host)) {
                            Match hm = DotEnvHostRegex.Match(ln);
                            if (hm.Success) {
                                host = CleanHostToken(hm.Groups[1].Value);
                            }
                        }
                    }
                } catch (Exception) {}
            }

            string envConfigPath = Environment.GetEnvironmentVariable("AISTUDIO_CONFIG_FILE");
            string cfgYamlPath = !string.IsNullOrWhiteSpace(envConfigPath)
                ? envConfigPath.Trim()
                : Path.Combine(appRoot, "config.yaml");

            if ((port <= 0 || string.IsNullOrEmpty(host)) && File.Exists(cfgYamlPath)) {
                try {
                    string[] lines = File.ReadAllLines(cfgYamlPath, Encoding.UTF8);
                    bool inServerSection = false;
                    for (int i = 0; i < lines.Length; i++) {
                        string ln = lines[i];
                        if (YamlServerHeaderRegex.IsMatch(ln)) {
                            inServerSection = true;
                            continue;
                        }
                        if (!inServerSection) continue;

                        string trimmed = ln.Trim();
                        if (trimmed.Length == 0 || trimmed[0] == '#') {
                            continue;
                        }
                        if (!char.IsWhiteSpace(ln[0])) {
                            inServerSection = false;
                            continue;
                        }

                        if (port <= 0) {
                            Match pm = YamlPortRegex.Match(ln);
                            if (pm.Success) {
                                int cand;
                                if (int.TryParse(pm.Groups[1].Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out cand) &&
                                    cand >= 1 && cand <= 65535) {
                                    port = cand;
                                }
                            }
                        }
                        if (string.IsNullOrEmpty(host)) {
                            Match hm = YamlHostRegex.Match(ln);
                            if (hm.Success) {
                                host = CleanHostToken(hm.Groups[1].Value);
                            }
                        }
                    }
                } catch (Exception) {}
            }

            if (port <= 0) port = 8080;
            // Desktop edition enables both localhost (127.0.0.1) and LAN (0.0.0.0) simultaneously by default
            // unless explicitly overridden by AISTUDIO_HOST environment variable.
            if (string.IsNullOrWhiteSpace(envHost) && (
                string.IsNullOrEmpty(host) ||
                string.Equals(host, "127.0.0.1", StringComparison.OrdinalIgnoreCase) ||
                string.Equals(host, "localhost", StringComparison.OrdinalIgnoreCase))) {
                host = "0.0.0.0";
            } else if (string.IsNullOrEmpty(host)) {
                host = "0.0.0.0";
            }

            return new GatewayEndpointConfig {
                Host = host,
                Port = port
            };
        }

        private static string CleanHostToken(string raw) {
            if (string.IsNullOrWhiteSpace(raw)) return "";
            string cleaned = raw.Trim().Trim('"', '\'').Trim();
            if (cleaned.IndexOfAny(new[] { '\r', '\n', '\0', ' ', '\t', '"' }) >= 0) {
                return "";
            }
            return cleaned;
        }
    }

    internal sealed class GatewayStateChangedEventArgs : EventArgs {
        public GatewayRunState State { get; private set; }
        public int Port { get; private set; }
        public string Host { get; private set; }
        public string Message { get; private set; }
        public string ErrorDetail { get; private set; }
        public bool IsLiteSetup { get; private set; }

        public GatewayStateChangedEventArgs(
            GatewayRunState state,
            int port,
            string host,
            string message,
            string errorDetail = "",
            bool isLiteSetup = false
        ) {
            State = state;
            Port = port;
            Host = host ?? "0.0.0.0";
            Message = message ?? "";
            ErrorDetail = errorDetail ?? "";
            IsLiteSetup = isLiteSetup;
        }
    }

    internal sealed class GatewaySupervisor : IDisposable {
        private const int MaxRingLines = 200;
        private const int HotRestartExitCode = 42;
        private const int AfInet = 2;
        private const int AfInet6 = 23;
        private const int TcpTableOwnerPidListener = 3;

        private static readonly Regex AnsiEscapeRegex =
            new Regex(@"\x1B\[[0-9;?]*[ -/]*[@-~]", RegexOptions.Compiled);

        [StructLayout(LayoutKind.Sequential)]
        private struct MIB_TCPROW_OWNER_PID {
            public uint state;
            public uint localAddr;
            public byte localPort1;
            public byte localPort2;
            public byte localPort3;
            public byte localPort4;
            public uint remoteAddr;
            public uint remotePort;
            public uint owningPid;

            public int LocalPort {
                get { return (localPort1 << 8) + localPort2; }
            }
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct MIB_TCP6ROW_OWNER_PID {
            [MarshalAs(UnmanagedType.ByValArray, SizeConst = 16)]
            public byte[] localAddr;
            public uint localScopeId;
            public byte localPort1;
            public byte localPort2;
            public byte localPort3;
            public byte localPort4;
            [MarshalAs(UnmanagedType.ByValArray, SizeConst = 16)]
            public byte[] remoteAddr;
            public uint remoteScopeId;
            public uint remotePort;
            public uint state;
            public uint owningPid;

            public int LocalPort {
                get { return (localPort1 << 8) + localPort2; }
            }
        }

        [DllImport("iphlpapi.dll", SetLastError = true)]
        private static extern uint GetExtendedTcpTable(
            IntPtr pTcpTable,
            ref int pdwSize,
            bool bOrder,
            int ulAf,
            int tableClass,
            uint reserved);

        private readonly string appRoot;
        private readonly string dataDir;
        private readonly ChildProcessJob processJob;
        private readonly SemaphoreSlim lifecycleGate = new SemaphoreSlim(1, 1);
        private readonly object ringLock = new object();
        private readonly Queue<string> logRing = new Queue<string>(MaxRingLines + 4);
        private readonly object procLock = new object();

        private Process gatewayProcess;
        private int activeProcessGeneration;
        private volatile bool intentionalStop;
        private volatile bool isDisposed;
        private volatile GatewayRunState currentState = GatewayRunState.Stopped;
        private volatile int currentPort = 8080;
        private volatile string currentHost = "0.0.0.0";

        public event EventHandler<GatewayStateChangedEventArgs> StateChanged;
        public event EventHandler<string> ProgressLineReceived;
        public event EventHandler<int> GatewayReady;
        public event EventHandler HotRestartRequested;

        public GatewayRunState State {
            get { return currentState; }
        }

        public int CurrentPort {
            get { return currentPort; }
        }

        public string CurrentHost {
            get { return currentHost; }
        }

        public GatewaySupervisor(string appRoot, string dataDir) {
            this.appRoot = appRoot;
            this.dataDir = dataDir;
            processJob = new ChildProcessJob();

            GatewayEndpointConfig initial = GatewayConfigResolver.Resolve(appRoot);
            currentPort = initial.Port;
            currentHost = initial.Host;
        }

        /// <summary>
        /// Removes stray root *.bat files ONLY when "AI Studio PG 反代.exe" exists in AppRoot
        /// (for example after an online update archive extracted legacy batch launchers).
        /// Never deletes anything during development when the .exe is not in AppRoot.
        /// </summary>
        public void CleanStrayRootBatFiles() {
            try {
                string deployedExe = Path.Combine(appRoot, "AI Studio PG 反代.exe");
                if (!File.Exists(deployedExe)) {
                    return;
                }
                string[] batFiles = Directory.GetFiles(appRoot, "*.bat", SearchOption.TopDirectoryOnly);
                for (int i = 0; i < batFiles.Length; i++) {
                    try { File.Delete(batFiles[i]); } catch (Exception) {}
                }
            } catch (Exception) {}
        }

        public async Task<bool> InitializeLiteEnvironmentAsync(
            Action<string> onProgressLine,
            CancellationToken cancellationToken = default(CancellationToken)
        ) {
            string setupScript = Path.Combine(appRoot, "scripts", "setup-portable.ps1");
            if (!File.Exists(setupScript)) {
                string msg = "未找到环境初始化脚本：" + setupScript;
                AppendRingLine("[setup] " + msg);
                if (onProgressLine != null) onProgressLine(msg);
                return false;
            }

            Directory.CreateDirectory(dataDir);
            string markerPath = Path.Combine(dataDir, ".venv_ready");
            try { if (File.Exists(markerPath)) File.Delete(markerPath); } catch (Exception) {}

            var psi = new ProcessStartInfo {
                FileName = "powershell.exe",
                Arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File \"" + setupScript + "\"",
                WorkingDirectory = appRoot,
                CreateNoWindow = true,
                UseShellExecute = false,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8
            };

            var tcs = new TaskCompletionSource<int>(TaskCreationOptions.RunContinuationsAsynchronously);
            Process proc = new Process {
                StartInfo = psi,
                EnableRaisingEvents = true
            };

            DataReceivedEventHandler lineHandler = delegate(object s, DataReceivedEventArgs e) {
                if (string.IsNullOrWhiteSpace(e.Data)) return;
                string clean = StripAnsi(e.Data).TrimEnd();
                if (clean.Length == 0) return;
                AppendRingLine(clean);
                if (onProgressLine != null) {
                    try { onProgressLine(clean); } catch (Exception) {}
                }
            };

            proc.OutputDataReceived += lineHandler;
            proc.ErrorDataReceived += lineHandler;
            proc.Exited += delegate {
                int code = -1;
                try { code = proc.ExitCode; } catch (Exception) {}
                tcs.TrySetResult(code);
            };

            try {
                if (!proc.Start()) {
                    return false;
                }
                processJob.AddProcess(proc);
                proc.BeginOutputReadLine();
                proc.BeginErrorReadLine();

                using (cancellationToken.Register(delegate {
                    try {
                        if (!proc.HasExited) RunHiddenTaskKill(proc.Id, true);
                    } catch (Exception) {}
                    tcs.TrySetCanceled();
                })) {
                    int exitCode = await tcs.Task.ConfigureAwait(false);
                    try { proc.WaitForExit(1500); } catch (Exception) {}

                    string venvPy = Path.Combine(appRoot, ".venv", "Scripts", "python.exe");
                    if (exitCode == 0 && File.Exists(venvPy)) {
                        WriteVenvReadyMarker(markerPath, venvPy);
                        return true;
                    }
                    return false;
                }
            } finally {
                try { proc.Dispose(); } catch (Exception) {}
            }
        }

        public async Task<bool> StartGatewayAsync(CancellationToken cancellationToken = default(CancellationToken)) {
            return await StartGatewayCoreAsync(false, cancellationToken).ConfigureAwait(false);
        }

        public async Task<bool> RestartGatewayAsync() {
            await StopGatewayAsync().ConfigureAwait(false);
            return await StartGatewayCoreAsync(false, CancellationToken.None).ConfigureAwait(false);
        }

        private async Task<bool> StartGatewayCoreAsync(bool isHotRestart, CancellationToken cancellationToken) {
            if (isDisposed) return false;

            await lifecycleGate.WaitAsync(cancellationToken).ConfigureAwait(false);
            try {
                if (isDisposed) return false;

                lock (procLock) {
                    if (gatewayProcess != null && !gatewayProcess.HasExited && currentState == GatewayRunState.Running && !isHotRestart) {
                        return true;
                    }
                }

                intentionalStop = false;
                CleanStrayRootBatFiles();
                ClearRingBuffer();

                GatewayEndpointConfig endpoint = GatewayConfigResolver.Resolve(appRoot);
                currentPort = endpoint.Port;
                currentHost = endpoint.Host;

                Directory.CreateDirectory(dataDir);

                string pythonExe = await ResolveAndPreparePythonAsync(endpoint, cancellationToken).ConfigureAwait(false);
                if (string.IsNullOrEmpty(pythonExe)) {
                    return false;
                }

                SetState(
                    isHotRestart ? GatewayRunState.HotRestarting : GatewayRunState.Starting,
                    endpoint.Port,
                    endpoint.Host,
                    isHotRestart
                        ? ("正在按最新配置平滑重启网关 (127.0.0.1:" + endpoint.Port.ToString(CultureInfo.InvariantCulture) + ")…")
                        : ("正在启动反代网关 (127.0.0.1:" + endpoint.Port.ToString(CultureInfo.InvariantCulture) + ")…"));

                await Task.Run(() => CleanupStaleProjectProcesses(endpoint.Port), cancellationToken).ConfigureAwait(false);

                string scriptPath = ResolveGatewayEntryScript(appRoot);
                if (string.IsNullOrEmpty(scriptPath)) {
                    string expectedPaths =
                        Path.Combine(appRoot, "windows-desktop", "desktop_main.py") + " / " +
                        Path.Combine(appRoot, "desktop_main.py") + " / " +
                        Path.Combine(appRoot, "main.py");
                    string missingMsg = "未找到网关入口文件：" + expectedPaths;
                    SetState(GatewayRunState.Crashed, endpoint.Port, endpoint.Host, "启动失败：缺少核心文件", missingMsg);
                    return false;
                }

                var psi = new ProcessStartInfo {
                    FileName = pythonExe,
                    Arguments = "\"" + scriptPath + "\" server --host \"" + endpoint.Host + "\" --port " + endpoint.Port.ToString(CultureInfo.InvariantCulture),
                    WorkingDirectory = appRoot,
                    CreateNoWindow = true,
                    UseShellExecute = false,
                    RedirectStandardOutput = true,
                    RedirectStandardError = true,
                    StandardOutputEncoding = Encoding.UTF8,
                    StandardErrorEncoding = Encoding.UTF8
                };

                psi.Environment["PYTHONPATH"] = Path.Combine(appRoot, "src") + Path.PathSeparator + appRoot;
                psi.Environment["PYTHONIOENCODING"] = "utf-8";
                psi.Environment["PYTHONUTF8"] = "1";
                psi.Environment["AISTUDIO_DOCKER_SUPERVISED"] = "1";
                psi.Environment["AISTUDIO_RESTART_EXIT_CODE"] = HotRestartExitCode.ToString(CultureInfo.InvariantCulture);
                psi.Environment["AISTUDIO_DESKTOP_SHELL"] = "1";
                psi.Environment["AISTUDIO_NO_BROWSER"] = "1";
                psi.Environment["AISTUDIO_DATA_DIR"] = dataDir;
                psi.Environment.Remove("AISTUDIO_WEB_PASSWORD");

                Process proc = new Process {
                    StartInfo = psi,
                    EnableRaisingEvents = true
                };

                int generation;
                lock (procLock) {
                    activeProcessGeneration++;
                    generation = activeProcessGeneration;
                    gatewayProcess = proc;
                }

                DataReceivedEventHandler outputHandler = delegate(object s, DataReceivedEventArgs e) {
                    if (string.IsNullOrEmpty(e.Data)) return;
                    string clean = StripAnsi(e.Data).TrimEnd();
                    if (clean.Length > 0) {
                        AppendRingLine(clean);
                    }
                };

                proc.OutputDataReceived += outputHandler;
                proc.ErrorDataReceived += outputHandler;
                proc.Exited += delegate {
                    OnGatewayProcessExited(proc, generation);
                };

                try {
                    if (!proc.Start()) {
                        SetState(GatewayRunState.Crashed, endpoint.Port, endpoint.Host, "无法启动 Python 进程", GetRecentDiagnosticLog());
                        return false;
                    }
                } catch (Exception ex) {
                    SetState(GatewayRunState.Crashed, endpoint.Port, endpoint.Host, "启动 Python 进程失败", ex.Message + "\n" + GetRecentDiagnosticLog());
                    return false;
                }

                processJob.AddProcess(proc);
                WritePidFile(proc.Id);
                proc.BeginOutputReadLine();
                proc.BeginErrorReadLine();

                // Poll GET http://127.0.0.1:<port>/health every 350ms up to 30 seconds
                bool healthy = await WaitForGatewayHealthAsync(proc, endpoint.HealthUrl, TimeSpan.FromSeconds(30), cancellationToken).ConfigureAwait(false);
                if (!healthy) {
                    int exitCode = 0;
                    bool exited = true;
                    try {
                        exited = proc.HasExited;
                        if (exited) exitCode = proc.ExitCode;
                    } catch (Exception) {}

                    if (!exited) {
                        StopProcessTreeQuietly(proc);
                    } else if (exitCode == HotRestartExitCode && !intentionalStop && !isDisposed) {
                        // Handled asynchronously by OnGatewayProcessExited hot-restart trigger
                        return true;
                    }

                    string reason = exited
                        ? ("网关进程提前退出 (ExitCode=" + exitCode.ToString(CultureInfo.InvariantCulture) + ")，请检查端口 " + endpoint.Port.ToString(CultureInfo.InvariantCulture) + " 是否被其他软件占用。")
                        : ("等待本地网关就绪超时 (30s)：" + endpoint.HealthUrl);
                    string diag = BuildStartupDiagnosticText(reason);
                    SetState(GatewayRunState.Crashed, endpoint.Port, endpoint.Host, "网关启动未就绪", diag);
                    return false;
                }

                SetState(
                    GatewayRunState.Running,
                    endpoint.Port,
                    endpoint.Host,
                    "运行中 (127.0.0.1:" + endpoint.Port.ToString(CultureInfo.InvariantCulture) + ")");

                EventHandler<int> readyHandler = GatewayReady;
                if (readyHandler != null) {
                    try { readyHandler(this, endpoint.Port); } catch (Exception) {}
                }
                return true;
            } finally {
                lifecycleGate.Release();
            }
        }

        internal static string ResolveGatewayEntryScript(string appRoot) {
            if (string.IsNullOrWhiteSpace(appRoot)) {
                return null;
            }

            string nestedDesktopMain = Path.Combine(appRoot, "windows-desktop", "desktop_main.py");
            if (File.Exists(nestedDesktopMain)) {
                return nestedDesktopMain;
            }

            string rootDesktopMain = Path.Combine(appRoot, "desktop_main.py");
            if (File.Exists(rootDesktopMain)) {
                return rootDesktopMain;
            }

            string fallbackMain = Path.Combine(appRoot, "main.py");
            if (File.Exists(fallbackMain)) {
                return fallbackMain;
            }

            return null;
        }

        private async Task<string> ResolveAndPreparePythonAsync(
            GatewayEndpointConfig endpoint,
            CancellationToken cancellationToken
        ) {
            // 1. Full Offline Edition: <AppRoot>\runtime\python\python.exe (instant start!)
            string offlinePython = Path.Combine(appRoot, "runtime", "python", "python.exe");
            if (File.Exists(offlinePython)) {
                return offlinePython;
            }

            // 2. Lite Edition: <AppRoot>\.venv\Scripts\python.exe
            string venvPython = Path.Combine(appRoot, ".venv", "Scripts", "python.exe");
            string markerPath = Path.Combine(dataDir, ".venv_ready");

            if (File.Exists(venvPython)) {
                if (IsVenvMarkerFastValid(venvPython, markerPath)) {
                    return venvPython;
                }
                bool probeOk = await Task.Run(() => ProbeVenvDependencies(venvPython), cancellationToken).ConfigureAwait(false);
                if (probeOk) {
                    WriteVenvReadyMarker(markerPath, venvPython);
                    return venvPython;
                }
            }

            // Missing or broken .venv -> run scripts\setup-portable.ps1 silently with live UI progress!
            SetState(
                GatewayRunState.PreparingEnvironment,
                endpoint.Port,
                endpoint.Host,
                "首次运行 · 正在配置独立 Python 运行环境…",
                "",
                true);

            EmitProgressLine("[setup] 正在准备独立 Python 3.12 运行环境与预编译依赖包（首次约需 1~2 分钟）…");

            bool setupOk = await InitializeLiteEnvironmentAsync(EmitProgressLine, cancellationToken).ConfigureAwait(false);
            if (!setupOk || !File.Exists(venvPython)) {
                string diag = BuildStartupDiagnosticText("初始化独立 Python 运行环境失败，请检查网络连接或系统代理后点击「重试」。");
                SetState(
                    GatewayRunState.Crashed,
                    endpoint.Port,
                    endpoint.Host,
                    "Python 运行环境配置失败",
                    diag,
                    true);
                return null;
            }

            return venvPython;
        }

        private bool IsVenvMarkerFastValid(string venvPython, string markerPath) {
            try {
                if (!File.Exists(markerPath)) return false;
                string sitePkg = Path.Combine(appRoot, ".venv", "Lib", "site-packages");
                return Directory.Exists(sitePkg) &&
                       File.Exists(Path.Combine(sitePkg, "fastapi", "__init__.py")) &&
                       File.Exists(Path.Combine(sitePkg, "uvicorn", "__init__.py")) &&
                       File.Exists(Path.Combine(sitePkg, "httpx", "__init__.py"));
            } catch (Exception) {
                return false;
            }
        }

        private static bool ProbeVenvDependencies(string pythonExe) {
            try {
                var psi = new ProcessStartInfo {
                    FileName = pythonExe,
                    Arguments = "-c \"import fastapi, httpx, pydantic, yaml, uvicorn, dotenv, tzdata, multipart\"",
                    CreateNoWindow = true,
                    UseShellExecute = false,
                    RedirectStandardOutput = true,
                    RedirectStandardError = true
                };
                using (Process p = Process.Start(psi)) {
                    if (p == null) return false;
                    if (!p.WaitForExit(12000)) {
                        try { p.Kill(); } catch (Exception) {}
                        return false;
                    }
                    return p.ExitCode == 0;
                }
            } catch (Exception) {
                return false;
            }
        }

        private static void WriteVenvReadyMarker(string markerPath, string venvPython) {
            try {
                File.WriteAllText(
                    markerPath,
                    venvPython + "\n" + DateTime.UtcNow.ToString("o", CultureInfo.InvariantCulture),
                    Encoding.UTF8);
            } catch (Exception) {}
        }

        private static async Task<bool> WaitForGatewayHealthAsync(
            Process proc,
            string healthUrl,
            TimeSpan timeout,
            CancellationToken cancellationToken
        ) {
            Stopwatch sw = Stopwatch.StartNew();
            using (var handler = new HttpClientHandler { UseProxy = false })
            using (var client = new HttpClient(handler) { Timeout = TimeSpan.FromMilliseconds(1500) }) {
                while (sw.Elapsed < timeout) {
                    cancellationToken.ThrowIfCancellationRequested();
                    if (proc.HasExited) {
                        return false;
                    }

                    try {
                        HttpResponseMessage resp = await client.GetAsync(healthUrl, cancellationToken).ConfigureAwait(false);
                        if (resp.IsSuccessStatusCode) {
                            return true;
                        }
                    } catch (OperationCanceledException) {
                        if (cancellationToken.IsCancellationRequested) throw;
                    } catch (Exception) {
                        // Still starting up; wait 350ms before next probe.
                    }

                    await Task.Delay(350, cancellationToken).ConfigureAwait(false);
                }
            }
            return false;
        }

        private void OnGatewayProcessExited(Process exitedProc, int generation) {
            if (isDisposed || intentionalStop) return;

            lock (procLock) {
                if (generation != activeProcessGeneration) {
                    return;
                }
            }

            int exitCode = -1;
            try { exitCode = exitedProc.ExitCode; } catch (Exception) {}

            // ExitCode 42 = supervised hot-restart requested by Web UI (port change or online update applied!)
            if (exitCode == HotRestartExitCode && !intentionalStop && !isDisposed) {
                EventHandler hotHandler = HotRestartRequested;
                if (hotHandler != null) {
                    try { hotHandler(this, EventArgs.Empty); } catch (Exception) {}
                }

                Task.Run(async delegate {
                    try {
                        await Task.Delay(450).ConfigureAwait(false);
                        if (!isDisposed && !intentionalStop) {
                            CleanStrayRootBatFiles();
                            await StartGatewayCoreAsync(true, CancellationToken.None).ConfigureAwait(false);
                        }
                    } catch (Exception ex) {
                        SetState(
                            GatewayRunState.Crashed,
                            currentPort,
                            currentHost,
                            "热重启网关失败",
                            ex.Message + "\n" + GetRecentDiagnosticLog());
                    }
                });
                return;
            }

            // If Startup WaitForGatewayHealthAsync is still polling, let StartGatewayCoreAsync report the startup crash cleanly.
            if (currentState == GatewayRunState.Starting || currentState == GatewayRunState.HotRestarting) {
                return;
            }

            string crashSummary = "网关服务进程意外退出 (ExitCode=" + exitCode.ToString(CultureInfo.InvariantCulture) + ")。";
            SetState(
                GatewayRunState.Crashed,
                currentPort,
                currentHost,
                "服务已异常停止",
                BuildStartupDiagnosticText(crashSummary));
        }

        public async Task StopGatewayAsync() {
            if (isDisposed) return;

            await lifecycleGate.WaitAsync().ConfigureAwait(false);
            try {
                intentionalStop = true;
                int portToWait = currentPort;
                SetState(GatewayRunState.Stopping, portToWait, currentHost, "正在停止反代服务…");

                await Task.Run(delegate {
                    StopActiveProcessAndChildren(portToWait);
                }).ConfigureAwait(false);

                SetState(GatewayRunState.Stopped, portToWait, currentHost, "已停止");
            } finally {
                lifecycleGate.Release();
            }
        }

        public void StopGatewayImmediate() {
            intentionalStop = true;
            StopActiveProcessAndChildren(currentPort);
            currentState = GatewayRunState.Stopped;
        }

        private void StopActiveProcessAndChildren(int port) {
            Process proc = null;
            lock (procLock) {
                activeProcessGeneration++;
                proc = gatewayProcess;
                gatewayProcess = null;
            }

            if (proc != null) {
                StopProcessTreeQuietly(proc);
                try { proc.Dispose(); } catch (Exception) {}
            }

            StopLocalSignerProcesses();
            DeletePidFile();

            if (port > 0) {
                WaitForPortRelease(port, 2500);
            }
        }

        private static void StopProcessTreeQuietly(Process proc) {
            if (proc == null) return;
            int pid = 0;
            try {
                if (proc.HasExited) return;
                pid = proc.Id;
            } catch (Exception) {
                return;
            }

            if (pid > 0) {
                // Brief graceful tree signal first, then forced tree kill so waa-signer.exe & venv child exit immediately
                RunHiddenTaskKill(pid, false);
                try {
                    if (proc.WaitForExit(700)) return;
                } catch (Exception) {}

                RunHiddenTaskKill(pid, true);
                try {
                    if (proc.WaitForExit(1200)) return;
                } catch (Exception) {}
            }

            try {
                if (!proc.HasExited) proc.Kill();
            } catch (Exception) {}
        }

        private void CleanupStaleProjectProcesses(int port) {
            bool killedAny = false;

            // 1. Check previous PID recorded in data\gateway.pid
            string pidFile = Path.Combine(dataDir, "gateway.pid");
            if (File.Exists(pidFile)) {
                try {
                    string rawPid = (File.ReadAllText(pidFile, Encoding.UTF8) ?? "").Trim();
                    int savedPid;
                    if (int.TryParse(rawPid, NumberStyles.Integer, CultureInfo.InvariantCulture, out savedPid) && savedPid > 0) {
                        if (IsProjectOwnedProcess(savedPid)) {
                            RunHiddenTaskKill(savedPid, true);
                            killedAny = true;
                        }
                    }
                } catch (Exception) {}
                DeletePidFile();
            }

            // 2. Clean up any stale process belonging to <AppRoot> still listening on <port>
            List<int> listeningPids = GetListeningPidsOnPort(port);
            for (int i = 0; i < listeningPids.Count; i++) {
                int pid = listeningPids[i];
                if (pid <= 4) continue;
                if (IsProjectOwnedProcess(pid)) {
                    RunHiddenTaskKill(pid, true);
                    killedAny = true;
                }
            }

            // 3. Clean up any stale <AppRoot>\waa-signer\bin\waa-signer.exe
            if (StopLocalSignerProcesses()) {
                killedAny = true;
            }

            if (killedAny) {
                WaitForPortRelease(port, 3000);
            }
        }

        private bool StopLocalSignerProcesses() {
            bool stoppedAny = false;
            string rootPrefix = appRoot.TrimEnd('\\', '/') + "\\";
            try {
                Process[] signers = Process.GetProcessesByName("waa-signer");
                for (int i = 0; i < signers.Length; i++) {
                    Process p = signers[i];
                    try {
                        string exePath = TryGetProcessExecutablePath(p);
                        if (!string.IsNullOrEmpty(exePath) &&
                            exePath.StartsWith(rootPrefix, StringComparison.OrdinalIgnoreCase)) {
                            try { p.Kill(); } catch (Exception) { RunHiddenTaskKill(p.Id, true); }
                            stoppedAny = true;
                        }
                    } finally {
                        try { p.Dispose(); } catch (Exception) {}
                    }
                }
            } catch (Exception) {}
            return stoppedAny;
        }

        private bool IsProjectOwnedProcess(int pid) {
            if (pid <= 4) return false;
            string rootPrefix = appRoot.TrimEnd('\\', '/') + "\\";
            try {
                using (Process p = Process.GetProcessById(pid)) {
                    if (p.HasExited) return false;
                    string exePath = TryGetProcessExecutablePath(p);
                    if (!string.IsNullOrEmpty(exePath) &&
                        exePath.StartsWith(rootPrefix, StringComparison.OrdinalIgnoreCase)) {
                        return true;
                    }

                    string procName = p.ProcessName ?? "";
                    if (procName.StartsWith("python", StringComparison.OrdinalIgnoreCase)) {
                        return IsPythonProcessCommandLineUnderRoot(pid, appRoot);
                    }
                }
            } catch (Exception) {}
            return false;
        }

        private static bool IsPythonProcessCommandLineUnderRoot(int pid, string rootDir) {
            try {
                // Only runs when <port> is already occupied by a python process whose base binary lives outside AppRoot (e.g. Windows venv)
                string script =
                    "$p = Get-CimInstance Win32_Process -Filter 'ProcessId=" + pid.ToString(CultureInfo.InvariantCulture) + "' -ErrorAction SilentlyContinue; " +
                    "if ($p) { Write-Output ($p.ExecutablePath + '|' + $p.CommandLine); " +
                    "if ($p.ParentProcessId) { $pp = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $p.ParentProcessId) -ErrorAction SilentlyContinue; " +
                    "if ($pp) { Write-Output ($pp.ExecutablePath + '|' + $pp.CommandLine) } } }";

                var psi = new ProcessStartInfo {
                    FileName = "powershell.exe",
                    Arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -Command \"" + script + "\"",
                    CreateNoWindow = true,
                    UseShellExecute = false,
                    RedirectStandardOutput = true,
                    RedirectStandardError = true,
                    StandardOutputEncoding = Encoding.UTF8
                };
                using (Process ps = Process.Start(psi)) {
                    if (ps == null) return false;
                    string output = ps.StandardOutput.ReadToEnd();
                    ps.WaitForExit(3000);
                    string normRoot = rootDir.TrimEnd('\\', '/');
                    return !string.IsNullOrEmpty(output) &&
                           output.IndexOf(normRoot, StringComparison.OrdinalIgnoreCase) >= 0;
                }
            } catch (Exception) {
                return false;
            }
        }

        private static string TryGetProcessExecutablePath(Process p) {
            try {
                return p.MainModule != null ? p.MainModule.FileName : null;
            } catch (Exception) {
                return null;
            }
        }

        private static void RunHiddenTaskKill(int pid, bool force) {
            if (pid <= 4) return;
            try {
                var psi = new ProcessStartInfo {
                    FileName = "taskkill.exe",
                    Arguments = "/PID " + pid.ToString(CultureInfo.InvariantCulture) + " /T" + (force ? " /F" : ""),
                    CreateNoWindow = true,
                    UseShellExecute = false,
                    RedirectStandardOutput = true,
                    RedirectStandardError = true
                };
                using (Process tk = Process.Start(psi)) {
                    if (tk != null) tk.WaitForExit(2500);
                }
            } catch (Exception) {}
        }

        private static void WaitForPortRelease(int port, int maxWaitMs) {
            Stopwatch sw = Stopwatch.StartNew();
            while (sw.ElapsedMilliseconds < maxWaitMs) {
                if (GetListeningPidsOnPort(port).Count == 0) {
                    return;
                }
                Thread.Sleep(150);
            }
        }

        private static List<int> GetListeningPidsOnPort(int targetPort) {
            var pids = new List<int>();
            if (targetPort <= 0) return pids;

            CollectTcp4ListeningPids(targetPort, pids);
            CollectTcp6ListeningPids(targetPort, pids);
            return pids;
        }

        private static void CollectTcp4ListeningPids(int targetPort, List<int> pids) {
            int bufferSize = 0;
            GetExtendedTcpTable(IntPtr.Zero, ref bufferSize, false, AfInet, TcpTableOwnerPidListener, 0);
            if (bufferSize <= 0) return;

            IntPtr buffer = Marshal.AllocHGlobal(bufferSize);
            try {
                uint ret = GetExtendedTcpTable(buffer, ref bufferSize, false, AfInet, TcpTableOwnerPidListener, 0);
                if (ret != 0) return;

                int count = Marshal.ReadInt32(buffer);
                IntPtr rowPtr = IntPtr.Add(buffer, sizeof(int));
                int rowSize = Marshal.SizeOf(typeof(MIB_TCPROW_OWNER_PID));
                for (int i = 0; i < count; i++) {
                    var row = (MIB_TCPROW_OWNER_PID)Marshal.PtrToStructure(rowPtr, typeof(MIB_TCPROW_OWNER_PID));
                    if (row.LocalPort == targetPort && row.owningPid > 0) {
                        int pid = (int)row.owningPid;
                        if (!pids.Contains(pid)) pids.Add(pid);
                    }
                    rowPtr = IntPtr.Add(rowPtr, rowSize);
                }
            } catch (Exception) {
            } finally {
                Marshal.FreeHGlobal(buffer);
            }
        }

        private static void CollectTcp6ListeningPids(int targetPort, List<int> pids) {
            int bufferSize = 0;
            GetExtendedTcpTable(IntPtr.Zero, ref bufferSize, false, AfInet6, TcpTableOwnerPidListener, 0);
            if (bufferSize <= 0) return;

            IntPtr buffer = Marshal.AllocHGlobal(bufferSize);
            try {
                uint ret = GetExtendedTcpTable(buffer, ref bufferSize, false, AfInet6, TcpTableOwnerPidListener, 0);
                if (ret != 0) return;

                int count = Marshal.ReadInt32(buffer);
                IntPtr rowPtr = IntPtr.Add(buffer, sizeof(int));
                int rowSize = Marshal.SizeOf(typeof(MIB_TCP6ROW_OWNER_PID));
                for (int i = 0; i < count; i++) {
                    var row = (MIB_TCP6ROW_OWNER_PID)Marshal.PtrToStructure(rowPtr, typeof(MIB_TCP6ROW_OWNER_PID));
                    if (row.LocalPort == targetPort && row.owningPid > 0) {
                        int pid = (int)row.owningPid;
                        if (!pids.Contains(pid)) pids.Add(pid);
                    }
                    rowPtr = IntPtr.Add(rowPtr, rowSize);
                }
            } catch (Exception) {
            } finally {
                Marshal.FreeHGlobal(buffer);
            }
        }

        private void WritePidFile(int pid) {
            try {
                Directory.CreateDirectory(dataDir);
                File.WriteAllText(
                    Path.Combine(dataDir, "gateway.pid"),
                    pid.ToString(CultureInfo.InvariantCulture),
                    Encoding.UTF8);
            } catch (Exception) {}
        }

        private void DeletePidFile() {
            try {
                string pidPath = Path.Combine(dataDir, "gateway.pid");
                if (File.Exists(pidPath)) File.Delete(pidPath);
            } catch (Exception) {}
        }

        private void EmitProgressLine(string line) {
            if (string.IsNullOrWhiteSpace(line)) return;
            EventHandler<string> handler = ProgressLineReceived;
            if (handler != null) {
                try { handler(this, line); } catch (Exception) {}
            }
        }

        private void SetState(
            GatewayRunState nextState,
            int port,
            string host,
            string message,
            string errorDetail = "",
            bool isLiteSetup = false
        ) {
            currentState = nextState;
            currentPort = port;
            currentHost = host ?? "0.0.0.0";

            EventHandler<GatewayStateChangedEventArgs> handler = StateChanged;
            if (handler != null) {
                try {
                    handler(this, new GatewayStateChangedEventArgs(nextState, port, currentHost, message, errorDetail, isLiteSetup));
                } catch (Exception) {}
            }
        }

        private void ClearRingBuffer() {
            lock (ringLock) {
                logRing.Clear();
            }
        }

        private void AppendRingLine(string line) {
            if (string.IsNullOrEmpty(line)) return;
            lock (ringLock) {
                while (logRing.Count >= MaxRingLines) {
                    logRing.Dequeue();
                }
                logRing.Enqueue(line);
            }
        }

        public string GetRecentDiagnosticLog(int maxLines = 80) {
            var snapshot = new List<string>();
            lock (ringLock) {
                foreach (string ln in logRing) {
                    snapshot.Add(ln);
                }
            }

            if (snapshot.Count == 0) {
                string logFile = Path.Combine(dataDir, "gateway.log");
                if (File.Exists(logFile)) {
                    try {
                        string[] diskLines = ReadTailLines(logFile, Math.Min(maxLines, 60));
                        snapshot.AddRange(diskLines);
                    } catch (Exception) {}
                }
            }

            if (snapshot.Count == 0) return "";
            int start = Math.Max(0, snapshot.Count - maxLines);
            var sb = new StringBuilder();
            for (int i = start; i < snapshot.Count; i++) {
                if (sb.Length > 0) sb.Append('\n');
                sb.Append(snapshot[i]);
            }
            return sb.ToString();
        }

        private string BuildStartupDiagnosticText(string headline) {
            string recent = GetRecentDiagnosticLog(60);
            if (string.IsNullOrWhiteSpace(recent)) {
                return headline;
            }
            return headline + "\n\n" + recent;
        }

        private static string[] ReadTailLines(string path, int tailCount) {
            var queue = new Queue<string>(tailCount + 2);
            using (var fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
            using (var sr = new StreamReader(fs, Encoding.UTF8)) {
                string line;
                while ((line = sr.ReadLine()) != null) {
                    if (queue.Count >= tailCount) queue.Dequeue();
                    queue.Enqueue(line);
                }
            }
            return queue.ToArray();
        }

        private static string StripAnsi(string input) {
            if (string.IsNullOrEmpty(input)) return "";
            return AnsiEscapeRegex.Replace(input, "");
        }

        public void Dispose() {
            if (isDisposed) return;
            isDisposed = true;
            intentionalStop = true;

            try { StopActiveProcessAndChildren(currentPort); } catch (Exception) {}
            try { processJob.Dispose(); } catch (Exception) {}
            try { lifecycleGate.Dispose(); } catch (Exception) {}
        }
    }
}
