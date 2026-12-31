using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;

namespace AiStudioPgProxy {
    internal static class Program {
        internal const string AppVersion = "1.0.0";
        internal const string AppShortName = "AI Studio PG 反代";
        internal const string AppDisplayTitle = "AI Studio PG 反代 · 纯本地端 v1.0.0";

        private static readonly object AssemblyCacheLock = new object();
        private static readonly Dictionary<string, Assembly> EmbeddedAssemblyCache =
            new Dictionary<string, Assembly>(StringComparer.OrdinalIgnoreCase);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern IntPtr LoadLibrary(string lpFileName);

        [STAThread]
        private static int Main(string[] args) {
            // CRITICAL JIT SAFETY: Register AssemblyResolve FIRST before invoking any method
            // whose signature or body references Microsoft.Web.WebView2.* types!
            AppDomain.CurrentDomain.AssemblyResolve += OnAssemblyResolve;

            string appRoot = ResolveAppRoot();
            string dataDir = ResolveDataDir(appRoot);

            string loaderFolder = Path.Combine(dataDir, "webview2-bin", "x64");
            string loaderDllPath = Path.Combine(loaderFolder, "WebView2Loader.dll");
            IntPtr preloadedLoader = ExtractAndPreloadWebView2Loader(loaderFolder, loaderDllPath);

            try {
                ConfigureWebView2LoaderFolder(loaderFolder);
            } catch (Exception) {
                // Handled during --self-test or UI WebView2 initialization with friendly diagnostics.
            }

            if (HasArg(args, "--self-test")) {
                return RunSelfTest(appRoot, dataDir, loaderDllPath, preloadedLoader);
            }

            bool startMinimized = HasArg(args, "--autostart") || HasArg(args, "--minimized");
            string dirHash = ComputeShortDirectoryHash(appRoot);
            string mutexName = "Local\\AiStudioPgProxy_Mutex_" + dirHash;
            string showEventName = "Local\\AiStudioPgProxy_Show_" + dirHash;

            using (var singleInstanceMutex = new Mutex(false, mutexName)) {
                bool acquired = false;
                try {
                    acquired = singleInstanceMutex.WaitOne(0, false);
                } catch (AbandonedMutexException) {
                    acquired = true;
                }

                if (!acquired) {
                    if (!startMinimized) {
                        SignalExistingInstance(showEventName);
                    }
                    return 0;
                }

                EventWaitHandle showEvent = null;
                try {
                    bool createdNew;
                    showEvent = new EventWaitHandle(false, EventResetMode.AutoReset, showEventName, out createdNew);
                    RunGui(appRoot, dataDir, startMinimized, showEvent);
                    return 0;
                } finally {
                    if (showEvent != null) {
                        try { showEvent.Dispose(); } catch (Exception) {}
                    }
                    try { singleInstanceMutex.ReleaseMutex(); } catch (Exception) {}
                }
            }
        }

        private static Assembly OnAssemblyResolve(object sender, ResolveEventArgs args) {
            if (args == null || string.IsNullOrEmpty(args.Name)) return null;

            string shortName = null;
            if (args.Name.StartsWith("Microsoft.Web.WebView2.Core", StringComparison.OrdinalIgnoreCase)) {
                shortName = "Microsoft.Web.WebView2.Core";
            } else if (args.Name.StartsWith("Microsoft.Web.WebView2.WinForms", StringComparison.OrdinalIgnoreCase)) {
                shortName = "Microsoft.Web.WebView2.WinForms";
            } else {
                try {
                    string parsed = new AssemblyName(args.Name).Name;
                    if (string.Equals(parsed, "Microsoft.Web.WebView2.Core", StringComparison.OrdinalIgnoreCase) ||
                        string.Equals(parsed, "Microsoft.Web.WebView2.WinForms", StringComparison.OrdinalIgnoreCase)) {
                        shortName = parsed;
                    }
                } catch (Exception) {
                    return null;
                }
            }

            if (string.IsNullOrEmpty(shortName)) return null;

            lock (AssemblyCacheLock) {
                Assembly cached;
                if (EmbeddedAssemblyCache.TryGetValue(shortName, out cached)) {
                    return cached;
                }

                string resourceName = "EmbeddedDll." + shortName + ".dll";
                Assembly executing = Assembly.GetExecutingAssembly();
                using (Stream stream = executing.GetManifestResourceStream(resourceName)) {
                    if (stream == null) return null;
                    using (var ms = new MemoryStream((int)Math.Max(stream.Length, 4096))) {
                        stream.CopyTo(ms);
                        Assembly loaded = Assembly.Load(ms.ToArray());
                        EmbeddedAssemblyCache[shortName] = loaded;
                        return loaded;
                    }
                }
            }
        }

        private static IntPtr ExtractAndPreloadWebView2Loader(string loaderFolder, string loaderDllPath) {
            try {
                Directory.CreateDirectory(loaderFolder);
                Assembly executing = Assembly.GetExecutingAssembly();
                using (Stream res = executing.GetManifestResourceStream("EmbeddedNative.WebView2Loader.dll")) {
                    if (res != null) {
                        byte[] bytes;
                        using (var ms = new MemoryStream((int)Math.Max(res.Length, 4096))) {
                            res.CopyTo(ms);
                            bytes = ms.ToArray();
                        }

                        bool needsWrite = true;
                        if (File.Exists(loaderDllPath)) {
                            try {
                                var fi = new FileInfo(loaderDllPath);
                                if (fi.Length == bytes.Length) {
                                    needsWrite = false;
                                }
                            } catch (IOException) {
                                needsWrite = false;
                            }
                        }

                        if (needsWrite) {
                            try {
                                File.WriteAllBytes(loaderDllPath, bytes);
                            } catch (IOException) {
                                // Already loaded or locked by an active instance; safe to reuse existing file.
                            } catch (UnauthorizedAccessException) {
                                // Locked by running process; safe if file already exists on disk.
                            }
                        }
                    }
                }

                if (File.Exists(loaderDllPath)) {
                    return LoadLibrary(loaderDllPath);
                }
            } catch (Exception) {
                // Reported cleanly by --self-test or WebView2 init handler.
            }
            return IntPtr.Zero;
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        private static void ConfigureWebView2LoaderFolder(string loaderFolder) {
            CoreWebView2Environment.SetLoaderDllFolderPath(loaderFolder);
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        private static int RunSelfTest(string appRoot, string dataDir, string loaderDllPath, IntPtr preloadedHandle) {
            try {
                Assembly coreAsm = Assembly.Load("Microsoft.Web.WebView2.Core");
                if (coreAsm == null) {
                    throw new InvalidOperationException("Failed to load embedded Microsoft.Web.WebView2.Core.");
                }

                Assembly winFormsAsm = Assembly.Load("Microsoft.Web.WebView2.WinForms");
                if (winFormsAsm == null) {
                    throw new InvalidOperationException("Failed to load embedded Microsoft.Web.WebView2.WinForms.");
                }

                if (!File.Exists(loaderDllPath)) {
                    throw new FileNotFoundException("Extracted WebView2Loader.dll not found.", loaderDllPath);
                }

                IntPtr handle = preloadedHandle != IntPtr.Zero ? preloadedHandle : LoadLibrary(loaderDllPath);
                if (handle == IntPtr.Zero) {
                    int err = Marshal.GetLastWin32Error();
                    throw new InvalidOperationException("LoadLibrary(WebView2Loader.dll) failed with Win32 error " + err);
                }

                using (var job = new ChildProcessJob()) {
                    if (!job.IsValid) {
                        throw new InvalidOperationException("ChildProcessJob creation failed.");
                    }
                }

                using (Stream icoStream = Assembly.GetExecutingAssembly().GetManifestResourceStream("AiStudioPgProxy.app.ico")) {
                    if (icoStream == null || icoStream.Length <= 0) {
                        throw new InvalidOperationException("Embedded AiStudioPgProxy.app.ico resource missing.");
                    }
                }

                GatewayEndpointConfig cfg = GatewayConfigResolver.Resolve(appRoot);
                if (cfg == null || cfg.Port < 1 || cfg.Port > 65535 || string.IsNullOrWhiteSpace(cfg.Host)) {
                    throw new InvalidOperationException("GatewayConfigResolver returned invalid endpoint config.");
                }

                if (string.IsNullOrWhiteSpace(dataDir)) {
                    throw new InvalidOperationException("DataDir resolution returned empty path.");
                }

                Console.WriteLine("SELF_TEST_OK");
                Console.Out.Flush();
                return 0;
            } catch (Exception ex) {
                try {
                    Console.Error.WriteLine("SELF_TEST_FAIL: " + ex);
                    Console.WriteLine("SELF_TEST_FAIL: " + ex.Message);
                    Console.Out.Flush();
                } catch (Exception) {}
                return 1;
            }
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        private static void RunGui(string appRoot, string dataDir, bool startMinimized, EventWaitHandle showEvent) {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new MainForm(appRoot, dataDir, startMinimized, showEvent));
        }

        internal static string ResolveAppRoot() {
            string baseDir = AppDomain.CurrentDomain.BaseDirectory ?? Environment.CurrentDirectory;
            string full = Path.GetFullPath(baseDir);
            string root = Path.GetPathRoot(full);
            if (!string.Equals(full, root, StringComparison.OrdinalIgnoreCase)) {
                full = full.TrimEnd('\\', '/');
            }
            return full;
        }

        internal static string ResolveDataDir(string appRoot) {
            string envData = Environment.GetEnvironmentVariable("AISTUDIO_DATA_DIR");
            if (!string.IsNullOrWhiteSpace(envData)) {
                try {
                    return Path.GetFullPath(envData.Trim());
                } catch (Exception) {}
            }
            return Path.Combine(appRoot, "data");
        }

        private static string ComputeShortDirectoryHash(string appRoot) {
            string normalized = (appRoot ?? "").TrimEnd('\\', '/').ToLowerInvariant();
            byte[] bytes = Encoding.UTF8.GetBytes(normalized);
            using (var sha = SHA256.Create()) {
                byte[] hash = sha.ComputeHash(bytes);
                var sb = new StringBuilder(12);
                for (int i = 0; i < 6; i++) {
                    sb.Append(hash[i].ToString("x2", CultureInfo.InvariantCulture));
                }
                return sb.ToString();
            }
        }

        private static void SignalExistingInstance(string showEventName) {
            try {
                using (EventWaitHandle existing = EventWaitHandle.OpenExisting(showEventName)) {
                    existing.Set();
                }
            } catch (Exception) {
                try {
                    bool created;
                    using (var fallback = new EventWaitHandle(false, EventResetMode.AutoReset, showEventName, out created)) {
                        fallback.Set();
                    }
                } catch (Exception) {}
            }
        }

        private static bool HasArg(string[] args, string flag) {
            if (args == null) return false;
            for (int i = 0; i < args.Length; i++) {
                if (string.Equals(args[i], flag, StringComparison.OrdinalIgnoreCase)) {
                    return true;
                }
            }
            return false;
        }
    }
}
