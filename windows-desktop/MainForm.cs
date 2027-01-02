using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;
using Microsoft.Win32;

namespace AiStudioPgProxy {
    internal sealed class MainForm : Form {
        private const string AppTitle = Program.AppDisplayTitle;
        private const string AutoStartRunSubKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
        private const string AutoStartValueName = "AiStudioPgProxy";

        private static readonly Color DarkCanvasBg = Color.FromArgb(0x0B, 0x0F, 0x19);
        private static readonly Color DarkTextFg = Color.FromArgb(0xF1, 0xF5, 0xF9);
        private static readonly Color LightCanvasBg = Color.FromArgb(0xF8, 0xFA, 0xFC);
        private static readonly Color LightTextFg = Color.FromArgb(0x0F, 0x17, 0x2A);

        [DllImport("dwmapi.dll")]
        private static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

        [DllImport("user32.dll", SetLastError = true)]
        private static extern IntPtr CreateIconFromResourceEx(
            byte[] pbIconBits,
            uint cbIconBits,
            bool fIcon,
            uint dwVersion,
            int cxDesired,
            int cyDesired,
            uint uFlags);

        [DllImport("user32.dll", SetLastError = true)]
        private static extern bool DestroyIcon(IntPtr hIcon);

        [DllImport("user32.dll")]
        private static extern bool SetForegroundWindow(IntPtr hWnd);

        [StructLayout(LayoutKind.Sequential)]
        private struct NativePoint {
            public int X;
            public int Y;
        }

        [DllImport("user32.dll")]
        private static extern IntPtr MonitorFromPoint(NativePoint pt, uint dwFlags);

        [DllImport("shcore.dll")]
        private static extern int GetDpiForMonitor(IntPtr hmonitor, int dpiType, out uint dpiX, out uint dpiY);

        [DllImport("user32.dll")]
        private static extern uint GetDpiForSystem();

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern uint GetLongPathName(string lpszShortPath, StringBuilder lpszLongPath, uint cchBuffer);

        private readonly string appRoot;
        private readonly string dataDir;
        private readonly EventWaitHandle showWindowEvent;
        private readonly GatewaySupervisor supervisor;
        private readonly List<string> pendingProgressLines = new List<string>();
        private readonly object splashStateLock = new object();

        private RegisteredWaitHandle showWindowWaitRegistration;
        private WebView2 webView;
        private Icon windowIcon;
        private Icon trayBaseIcon;
        private Icon currentBadgedTrayIcon;
        private NotifyIcon trayIcon;
        private ContextMenuStrip trayMenu;

        private ToolStripMenuItem trayAutoStartEnableItem;
        private ToolStripMenuItem trayAutoStartDisableItem;
        private ToolStripMenuItem trayCloseToTrayItem;
        private ToolStripMenuItem trayCloseExitAppItem;

        private bool allowVisible;
        private bool closeToTrayEnabled = true;
        private Rectangle lastNormalBounds;
        private bool lastWasMaximized;
        private bool pendingInitialMaximize;
        private bool boundsTrackingReady;
        private bool isLightTheme;
        private bool webViewInitialized;
        private bool webViewInitializing;
        private bool showingSplashSurface;
        private bool splashDomReady;
        private bool explicitExit;
        private bool exitInProgress;
        private bool shownMinimizeBalloonOnce;
        private int startupInitiated;
        private int silentBrowserBootTriggered;
        private int cleanupOnce;

        private GatewayStateChangedEventArgs latestGatewayEvent;

        public MainForm(string appRoot, string dataDir, bool startMinimized, EventWaitHandle showEvent) {
            this.appRoot = appRoot;
            this.dataDir = dataDir;
            showWindowEvent = showEvent;
            allowVisible = !startMinimized;

            isLightTheme = DetectWindowsLightTheme();

            Text = AppTitle;
            StartPosition = FormStartPosition.Manual;
            AutoScaleMode = AutoScaleMode.None;
            BackColor = isLightTheme ? LightCanvasBg : DarkCanvasBg;
            ForeColor = isLightTheme ? LightTextFg : DarkTextFg;
            ApplyDpiScaledOrRememberedBounds(startMinimized);

            LoadEmbeddedAppIcons();
            if (windowIcon != null) {
                Icon = windowIcon;
            }

            webView = new WebView2 {
                Dock = DockStyle.Fill,
                DefaultBackgroundColor = isLightTheme ? LightCanvasBg : DarkCanvasBg
            };
            Controls.Add(webView);

            supervisor = new GatewaySupervisor(appRoot, dataDir);
            latestGatewayEvent = new GatewayStateChangedEventArgs(
                GatewayRunState.Starting,
                supervisor.CurrentPort,
                supervisor.CurrentHost,
                "正在启动反代网关…");

            supervisor.StateChanged += OnSupervisorStateChanged;
            supervisor.ProgressLineReceived += OnSupervisorProgressLine;
            supervisor.GatewayReady += OnSupervisorGatewayReady;
            supervisor.HotRestartRequested += OnSupervisorHotRestartRequested;

            closeToTrayEnabled = LoadCloseToTrayPreference();
            InitializeTray();
            RegisterSingleInstanceShowSignal();
            SystemEvents.UserPreferenceChanged += OnSystemUserPreferenceChanged;

            Shown += OnFormShown;
            ResizeEnd += OnFormResizeEnd;
            SizeChanged += OnFormSizeChanged;
            LocationChanged += OnFormLocationChanged;
            FormClosing += OnFormClosing;
            FormClosed += delegate { CleanupAllResources(); };

            UpdateWindowAndTrayChrome();

            if (startMinimized) {
                ShowInTaskbar = false;
                // Ensure the Win32 HWND exists immediately so single-instance wakeup and UI marshaling work while hidden in tray.
                IntPtr unusedHandle = Handle;
            }
        }

        protected override void SetVisibleCore(bool value) {
            if (!allowVisible) {
                if (!IsHandleCreated) {
                    CreateHandle();
                }
                base.SetVisibleCore(false);
                return;
            }
            base.SetVisibleCore(value);
        }

        protected override void OnHandleCreated(EventArgs e) {
            base.OnHandleCreated(e);
            ApplyDwmTitlebarTheme(isLightTheme);
            BeginGatewayStartupOnce();
        }

        private async void OnFormShown(object sender, EventArgs e) {
            if (pendingInitialMaximize) {
                pendingInitialMaximize = false;
                if (WindowState != FormWindowState.Maximized) {
                    WindowState = FormWindowState.Maximized;
                }
            }
            boundsTrackingReady = true;
            BeginGatewayStartupOnce();
            await EnsureWebViewInitializedAsync();
        }

        private void OnFormResizeEnd(object sender, EventArgs e) {
            if (CaptureCurrentWindowPlacement()) {
                PersistWindowPlacementPreference();
            }
        }

        private void OnFormSizeChanged(object sender, EventArgs e) {
            if (!boundsTrackingReady || IsDisposed || !Visible) return;
            bool prevMaximized = lastWasMaximized;
            if (CaptureCurrentWindowPlacement() && lastWasMaximized != prevMaximized) {
                PersistWindowPlacementPreference();
            }
        }

        private void OnFormLocationChanged(object sender, EventArgs e) {
            if (!boundsTrackingReady || IsDisposed || !Visible) return;
            CaptureCurrentWindowPlacement();
        }

        private void BeginGatewayStartupOnce() {
            if (Interlocked.Exchange(ref startupInitiated, 1) != 0) {
                return;
            }
            Task.Run(async delegate {
                await supervisor.StartGatewayAsync().ConfigureAwait(false);
            });
        }

        private static int ResolveMonitorDpi(Point cursorPt) {
            try {
                var npt = new NativePoint { X = cursorPt.X, Y = cursorPt.Y };
                IntPtr hMon = MonitorFromPoint(npt, 2); // MONITOR_DEFAULTTONEAREST
                if (hMon != IntPtr.Zero) {
                    uint dpiX;
                    uint dpiY;
                    int hr = GetDpiForMonitor(hMon, 0, out dpiX, out dpiY); // MDT_EFFECTIVE_DPI
                    if (hr == 0 && dpiX >= 72 && dpiX <= 576) {
                        return (int)dpiX;
                    }
                }
            } catch (Exception) {}

            try {
                uint sysDpi = GetDpiForSystem();
                if (sysDpi >= 72 && sysDpi <= 576) {
                    return (int)sysDpi;
                }
            } catch (Exception) {}

            try {
                using (Graphics g = Graphics.FromHwnd(IntPtr.Zero)) {
                    int gDpi = (int)Math.Round(g.DpiX);
                    if (gDpi >= 72 && gDpi <= 576) {
                        return gDpi;
                    }
                }
            } catch (Exception) {}

            return 96;
        }

        private void ApplyDpiScaledOrRememberedBounds(bool startMinimized) {
            Point cursorPt = Cursor.Position;
            int dpi = ResolveMonitorDpi(cursorPt);
            if (IsHandleCreated) {
                try {
                    if (DeviceDpi >= 72 && DeviceDpi <= 576) {
                        dpi = DeviceDpi;
                    }
                } catch (Exception) {}
            }
            float scale = Math.Max(1.0f, dpi / 96.0f);

            Rectangle workArea = Screen.FromPoint(cursorPt).WorkingArea;
            int minW = Math.Min((int)Math.Round(480 * scale), Math.Max(380, workArea.Width - 40));
            int minH = Math.Min((int)Math.Round(580 * scale), Math.Max(440, workArea.Height - 40));
            MinimumSize = new Size(minW, minH);

            int defaultW = Math.Max(minW, Math.Min((int)Math.Round(1220 * scale), (int)Math.Round(workArea.Width * 0.92)));
            int defaultH = Math.Max(minH, Math.Min((int)Math.Round(820 * scale), (int)Math.Round(workArea.Height * 0.90)));

            Dictionary<string, object> prefs = LoadDesktopShellPrefsDict();
            int savedW = ReadPrefsInt(prefs, "window_width", 0);
            int savedH = ReadPrefsInt(prefs, "window_height", 0);
            bool hasSavedX;
            bool hasSavedY;
            int savedX = ReadPrefsIntOptional(prefs, "window_x", out hasSavedX);
            int savedY = ReadPrefsIntOptional(prefs, "window_y", out hasSavedY);
            bool savedMax = ReadPrefsBool(prefs, "window_maximized", false);

            if (savedW >= 320 && savedH >= 320) {
                int initX = hasSavedX ? savedX : (workArea.Left + Math.Max(0, (workArea.Width - savedW) / 2));
                int initY = hasSavedY ? savedY : (workArea.Top + Math.Max(0, (workArea.Height - savedH) / 2));
                Rectangle clamped = ClampWindowBoundsToScreens(initX, initY, savedW, savedH, MinimumSize, workArea);
                Bounds = clamped;
                lastNormalBounds = clamped;
                lastWasMaximized = savedMax;
                if (savedMax && !startMinimized) {
                    pendingInitialMaximize = true;
                }
            } else {
                int defX = workArea.Left + Math.Max(0, (workArea.Width - defaultW) / 2);
                int defY = workArea.Top + Math.Max(0, (workArea.Height - defaultH) / 2);
                var defRect = new Rectangle(defX, defY, defaultW, defaultH);
                Bounds = defRect;
                lastNormalBounds = defRect;
                lastWasMaximized = false;
            }
        }

        private static Rectangle ClampWindowBoundsToScreens(
            int x,
            int y,
            int width,
            int height,
            Size minSize,
            Rectangle fallbackWorkArea
        ) {
            int w = Math.Max(minSize.Width, width);
            int h = Math.Max(minSize.Height, height);
            var candidate = new Rectangle(x, y, w, h);

            bool visibleOnAnyScreen = false;
            Rectangle targetWorkArea = fallbackWorkArea;
            Screen[] screens = Screen.AllScreens;
            for (int i = 0; i < screens.Length; i++) {
                Rectangle wa = screens[i].WorkingArea;
                Rectangle headerProbe = new Rectangle(x, y, Math.Min(w, 240), Math.Min(h, 80));
                if (wa.IntersectsWith(headerProbe) || wa.IntersectsWith(candidate)) {
                    visibleOnAnyScreen = true;
                    targetWorkArea = Screen.FromRectangle(candidate).WorkingArea;
                    break;
                }
            }

            w = Math.Max(minSize.Width, Math.Min(w, targetWorkArea.Width));
            h = Math.Max(minSize.Height, Math.Min(h, targetWorkArea.Height));

            if (!visibleOnAnyScreen) {
                int cx = targetWorkArea.Left + Math.Max(0, (targetWorkArea.Width - w) / 2);
                int cy = targetWorkArea.Top + Math.Max(0, (targetWorkArea.Height - h) / 2);
                return new Rectangle(cx, cy, w, h);
            }

            int clampedX = Math.Max(targetWorkArea.Left - Math.Max(0, w - 160), Math.Min(x, targetWorkArea.Right - Math.Min(w, 160)));
            int clampedY = Math.Max(targetWorkArea.Top, Math.Min(y, targetWorkArea.Bottom - Math.Min(h, 80)));
            return new Rectangle(clampedX, clampedY, w, h);
        }

        private bool CaptureCurrentWindowPlacement() {
            if (!boundsTrackingReady || IsDisposed || !Visible) return false;
            FormWindowState ws = WindowState;
            if (ws == FormWindowState.Minimized) return false;

            bool changed = false;
            if (ws == FormWindowState.Normal) {
                Rectangle cur = Bounds;
                if (cur.Width >= MinimumSize.Width && cur.Height >= MinimumSize.Height && cur.X > -16000 && cur.Y > -16000) {
                    if (cur != lastNormalBounds) {
                        lastNormalBounds = cur;
                        changed = true;
                    }
                }
                if (lastWasMaximized) {
                    lastWasMaximized = false;
                    changed = true;
                }
            } else if (ws == FormWindowState.Maximized) {
                Rectangle rb = RestoreBounds;
                if (rb.Width >= MinimumSize.Width && rb.Height >= MinimumSize.Height && rb.X > -16000 && rb.Y > -16000) {
                    if (rb != lastNormalBounds) {
                        lastNormalBounds = rb;
                        changed = true;
                    }
                }
                if (!lastWasMaximized) {
                    lastWasMaximized = true;
                    changed = true;
                }
            }
            return changed;
        }

        private void PersistWindowPlacementPreference() {
            if (lastNormalBounds.Width < 320 || lastNormalBounds.Height < 320) return;
            try {
                Dictionary<string, object> dict = LoadDesktopShellPrefsDict();
                dict["window_x"] = lastNormalBounds.X;
                dict["window_y"] = lastNormalBounds.Y;
                dict["window_width"] = lastNormalBounds.Width;
                dict["window_height"] = lastNormalBounds.Height;
                dict["window_maximized"] = lastWasMaximized;
                SaveDesktopShellPrefsDict(dict);
            } catch (Exception) {}
        }

        private static bool DetectWindowsLightTheme() {
            try {
                object val = Registry.GetValue(
                    @"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
                    "AppsUseLightTheme",
                    0);
                if (val is int) {
                    return ((int)val) != 0;
                }
            } catch (Exception) {}
            return false;
        }

        private void OnSystemUserPreferenceChanged(object sender, UserPreferenceChangedEventArgs e) {
            if (IsDisposed || e.Category != UserPreferenceCategory.General) return;
            bool nextLight = DetectWindowsLightTheme();
            if (nextLight == isLightTheme) return;

            PostToUi(delegate {
                isLightTheme = nextLight;
                Color bg = isLightTheme ? LightCanvasBg : DarkCanvasBg;
                Color fg = isLightTheme ? LightTextFg : DarkTextFg;
                BackColor = bg;
                ForeColor = fg;
                if (webView != null && !webView.IsDisposed) {
                    try { webView.DefaultBackgroundColor = bg; } catch (Exception) {}
                }
                if (IsHandleCreated) {
                    ApplyDwmTitlebarTheme(isLightTheme);
                }
                PushSplashUpdateToWebView();
            });
        }

        private void ApplyDwmTitlebarTheme(bool light) {
            if (!IsHandleCreated) return;
            try {
                int useDark = light ? 0 : 1;
                // Attribute 20 = DWMWA_USE_IMMERSIVE_DARK_MODE (Win10 2004+ & Win11)
                int hr = DwmSetWindowAttribute(Handle, 20, ref useDark, sizeof(int));
                if (hr != 0) {
                    // Attribute 19 = older Win10 1809/1903/1909 fallback
                    DwmSetWindowAttribute(Handle, 19, ref useDark, sizeof(int));
                }
            } catch (Exception) {}
        }

        private void LoadEmbeddedAppIcons() {
            byte[] icoBytes = null;
            try {
                Assembly asm = Assembly.GetExecutingAssembly();
                using (Stream s = asm.GetManifestResourceStream("AiStudioPgProxy.app.ico")) {
                    if (s != null) {
                        using (var ms = new MemoryStream((int)Math.Max(s.Length, 1024))) {
                            s.CopyTo(ms);
                            icoBytes = ms.ToArray();
                        }
                    }
                }
            } catch (Exception) {}

            if (icoBytes != null && icoBytes.Length > 22) {
                windowIcon = TryCreateIconFromIcoBytes(icoBytes, 48) ?? TryCreateStandardIcon(icoBytes);
                trayBaseIcon = TryCreateIconFromIcoBytes(icoBytes, 32) ?? TryCreateStandardIcon(icoBytes);
            }

            if (windowIcon == null) {
                try { windowIcon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch (Exception) {}
            }
            if (windowIcon == null) {
                windowIcon = (Icon)SystemIcons.Application.Clone();
            }
            if (trayBaseIcon == null) {
                trayBaseIcon = (Icon)windowIcon.Clone();
            }
        }

        private static Icon TryCreateStandardIcon(byte[] icoBytes) {
            try {
                using (var ms = new MemoryStream(icoBytes)) {
                    return new Icon(ms);
                }
            } catch (Exception) {
                return null;
            }
        }

        /// <summary>
        /// Directly creates a crisp 32-bit RGBA Win32 HICON from PNG-compressed frames inside app.ico
        /// via CreateIconFromResourceEx, avoiding .NET Framework 4.8 System.Drawing.Icon limitations on all-PNG .ico streams.
        /// </summary>
        private static Icon TryCreateIconFromIcoBytes(byte[] icoBytes, int desiredSize) {
            try {
                if (icoBytes == null || icoBytes.Length < 22) return null;
                int reserved = icoBytes[0] | (icoBytes[1] << 8);
                int type = icoBytes[2] | (icoBytes[3] << 8);
                int count = icoBytes[4] | (icoBytes[5] << 8);
                if (reserved != 0 || type != 1 || count <= 0 || 6 + count * 16 > icoBytes.Length) {
                    return null;
                }

                int bestIndex = -1;
                int bestScore = int.MaxValue;
                int bestOffset = 0;
                int bestLength = 0;

                for (int i = 0; i < count; i++) {
                    int entryPos = 6 + i * 16;
                    int w = icoBytes[entryPos] == 0 ? 256 : icoBytes[entryPos];
                    int len = BitConverter.ToInt32(icoBytes, entryPos + 8);
                    int off = BitConverter.ToInt32(icoBytes, entryPos + 12);
                    if (len <= 0 || off < 0 || off + len > icoBytes.Length) continue;

                    int diff = w >= desiredSize ? (w - desiredSize) : (desiredSize - w + 512);
                    if (diff < bestScore) {
                        bestScore = diff;
                        bestIndex = i;
                        bestOffset = off;
                        bestLength = len;
                    }
                }

                if (bestIndex < 0) return null;
                byte[] frameBytes = new byte[bestLength];
                Buffer.BlockCopy(icoBytes, bestOffset, frameBytes, 0, bestLength);

                IntPtr hIcon = CreateIconFromResourceEx(
                    frameBytes,
                    (uint)frameBytes.Length,
                    true,
                    0x00030000,
                    desiredSize,
                    desiredSize,
                    0);
                if (hIcon == IntPtr.Zero) return null;

                try {
                    using (Icon wrapper = Icon.FromHandle(hIcon)) {
                        return (Icon)wrapper.Clone();
                    }
                } finally {
                    DestroyIcon(hIcon);
                }
            } catch (Exception) {
                return null;
            }
        }

        private async Task EnsureWebViewInitializedAsync() {
            if (webViewInitialized || webViewInitializing || IsDisposed) return;
            webViewInitializing = true;
            try {
                string userDataFolder = Path.Combine(dataDir, "webview2-userdata");
                Directory.CreateDirectory(userDataFolder);

                CoreWebView2Environment env = await CoreWebView2Environment.CreateAsync(null, userDataFolder, null);
                if (IsDisposed) return;
                await webView.EnsureCoreWebView2Async(env);
                if (IsDisposed) return;

                CoreWebView2 core = webView.CoreWebView2;
                bool enableDevTools = string.Equals(
                    Environment.GetEnvironmentVariable("AISTUDIO_WEBVIEW_DEVTOOLS"),
                    "1",
                    StringComparison.Ordinal);

                core.Settings.AreDevToolsEnabled = enableDevTools;
                core.Settings.IsStatusBarEnabled = false;
                core.Settings.AreBrowserAcceleratorKeysEnabled = true;

                core.NewWindowRequested += OnCoreWebViewNewWindowRequested;
                core.WebMessageReceived += OnCoreWebViewMessageReceived;
                core.NavigationCompleted += delegate {
                    if (showingSplashSurface) {
                        splashDomReady = true;
                        PushSplashUpdateToWebView();
                    }
                };

                webViewInitialized = true;

                if (supervisor.State == GatewayRunState.Running) {
                    NavigateToGatewayConsole(supervisor.CurrentPort, false);
                } else {
                    ShowSplashSurface();
                }
            } catch (Exception ex) {
                MessageBox.Show(
                    this,
                    "无法初始化 Microsoft Edge WebView2 组件。\n请确认系统已自带或安装 Microsoft Edge WebView2 Runtime。\n\n错误详情：" + ex.Message,
                    AppTitle,
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
            } finally {
                webViewInitializing = false;
            }
        }

        private void OnCoreWebViewNewWindowRequested(object sender, CoreWebView2NewWindowRequestedEventArgs e) {
            if (e == null || string.IsNullOrWhiteSpace(e.Uri)) return;

            Uri targetUri;
            if (!Uri.TryCreate(e.Uri, UriKind.Absolute, out targetUri)) {
                e.Handled = true;
                return;
            }

            int activePort = supervisor.CurrentPort;
            bool isLocalGateway =
                (string.Equals(targetUri.Scheme, Uri.UriSchemeHttp, StringComparison.OrdinalIgnoreCase) ||
                 string.Equals(targetUri.Scheme, Uri.UriSchemeHttps, StringComparison.OrdinalIgnoreCase)) &&
                (string.Equals(targetUri.Host, "127.0.0.1", StringComparison.OrdinalIgnoreCase) ||
                 string.Equals(targetUri.Host, "localhost", StringComparison.OrdinalIgnoreCase)) &&
                targetUri.Port == activePort;

            if (isLocalGateway) {
                string lowerPath = (targetUri.AbsolutePath ?? "").ToLowerInvariant();
                bool looksLikeDownload =
                    lowerPath.EndsWith(".zip", StringComparison.Ordinal) ||
                    lowerPath.EndsWith(".json", StringComparison.Ordinal) && targetUri.Query.IndexOf("download", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    lowerPath.IndexOf("/export", StringComparison.Ordinal) >= 0;

                if (!looksLikeDownload && webView != null && webView.CoreWebView2 != null) {
                    e.Handled = true;
                    webView.CoreWebView2.Navigate(targetUri.AbsoluteUri);
                }
                return;
            }

            // External links (e.g. https://aistudio.google.com/... verification/PG pages, GitHub Releases)
            // open cleanly in the user's real default browser!
            e.Handled = true;
            BrowserSilentLauncher.OpenUrlInDefaultBrowser(targetUri.AbsoluteUri);
        }

        private void OnCoreWebViewMessageReceived(object sender, CoreWebView2WebMessageReceivedEventArgs e) {
            if (e == null) return;
            string rawJson = null;
            try {
                rawJson = e.WebMessageAsJson;
            } catch (Exception) {
                try { rawJson = e.TryGetWebMessageAsString(); } catch (Exception) {}
            }
            if (string.IsNullOrWhiteSpace(rawJson)) return;

            string trimmed = rawJson.Trim();
            string action = "";
            if (trimmed.StartsWith("{", StringComparison.Ordinal)) {
                try {
                    var dict = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(trimmed);
                    object actObj;
                    if (dict != null && dict.TryGetValue("action", out actObj) && actObj != null) {
                        action = Convert.ToString(actObj, CultureInfo.InvariantCulture) ?? "";
                    }
                } catch (Exception) {}
            } else {
                action = trimmed.Trim('"');
            }

            if (string.Equals(action, "retry", StringComparison.OrdinalIgnoreCase)) {
                TriggerStartOrRestartFromUi(true);
            } else if (string.Equals(action, "open_logs", StringComparison.OrdinalIgnoreCase)) {
                OpenGatewayLogFile();
            } else if (string.Equals(action, "open_data", StringComparison.OrdinalIgnoreCase)) {
                OpenConfigAndDataDirectory();
            } else if (string.Equals(action, "splash_ready", StringComparison.OrdinalIgnoreCase)) {
                splashDomReady = true;
                PushSplashUpdateToWebView();
            }
        }

        private void OnSupervisorStateChanged(object sender, GatewayStateChangedEventArgs e) {
            lock (splashStateLock) {
                latestGatewayEvent = e;
                if (e.State == GatewayRunState.Starting || e.State == GatewayRunState.HotRestarting) {
                    pendingProgressLines.Clear();
                }
            }

            PostToUi(delegate {
                UpdateWindowAndTrayChrome();

                if (!webViewInitialized || webView == null || webView.CoreWebView2 == null) {
                    return;
                }

                if (e.State == GatewayRunState.Running) {
                    NavigateToGatewayConsole(e.Port, false);
                } else {
                    if (!showingSplashSurface) {
                        ShowSplashSurface();
                    } else {
                        PushSplashUpdateToWebView();
                    }
                }
            });
        }

        private void OnSupervisorProgressLine(object sender, string line) {
            if (string.IsNullOrWhiteSpace(line)) return;
            lock (splashStateLock) {
                if (pendingProgressLines.Count >= 160) {
                    pendingProgressLines.RemoveAt(0);
                }
                pendingProgressLines.Add(line);
            }

            PostToUi(delegate {
                if (showingSplashSurface && splashDomReady) {
                    PushSplashUpdateToWebView();
                }
            });
        }

        private void OnSupervisorHotRestartRequested(object sender, EventArgs e) {
            PostToUi(delegate {
                UpdateWindowAndTrayChrome();
            });
        }

        private void OnSupervisorGatewayReady(object sender, int readyPort) {
            PostToUi(delegate {
                UpdateWindowAndTrayChrome();
                NavigateToGatewayConsole(readyPort, true);
            });

            if (Interlocked.Exchange(ref silentBrowserBootTriggered, 1) == 0) {
                Task.Run(() => BrowserSilentLauncher.TrySilentAutoLaunchAsync(appRoot, dataDir, readyPort));
            }
        }

        private void NavigateToGatewayConsole(int port, bool forceRefreshIfSameOrigin) {
            if (!webViewInitialized || webView == null || webView.CoreWebView2 == null) return;

            string targetUrl = "http://127.0.0.1:" + port.ToString(CultureInfo.InvariantCulture) + "/";
            showingSplashSurface = false;
            splashDomReady = false;

            try {
                string currentSrc = webView.CoreWebView2.Source ?? "";
                Uri curUri;
                if (Uri.TryCreate(currentSrc, UriKind.Absolute, out curUri) &&
                    string.Equals(curUri.Host, "127.0.0.1", StringComparison.OrdinalIgnoreCase) &&
                    curUri.Port == port) {
                    if (forceRefreshIfSameOrigin) {
                        webView.CoreWebView2.Reload();
                    }
                    return;
                }
                webView.CoreWebView2.Navigate(targetUrl);
            } catch (Exception) {}
        }

        private void ShowSplashSurface() {
            if (!webViewInitialized || webView == null || webView.CoreWebView2 == null) return;
            showingSplashSurface = true;
            splashDomReady = false;
            try {
                webView.NavigateToString(BuildSplashHtml(isLightTheme));
            } catch (Exception) {}
        }

        private void PushSplashUpdateToWebView() {
            if (!webViewInitialized || !showingSplashSurface || !splashDomReady ||
                webView == null || webView.CoreWebView2 == null || IsDisposed) {
                return;
            }

            GatewayStateChangedEventArgs snap;
            string joinedLogs;
            lock (splashStateLock) {
                snap = latestGatewayEvent;
                joinedLogs = pendingProgressLines.Count > 0
                    ? string.Join("\n", pendingProgressLines.ToArray())
                    : "";
            }

            if (snap == null) return;

            string badge;
            string headline;
            string subtitle;
            bool isError = false;
            bool isStopped = false;
            bool showBusyBar = true;

            switch (snap.State) {
                case GatewayRunState.PreparingEnvironment:
                    badge = "首次运行 · 环境初始化";
                    headline = "首次运行 · 正在配置独立 Python 运行环境…";
                    subtitle = "正在后台静默创建 .venv 并安装预编译依赖包，无需弹出黑框终端，请稍候 1~2 分钟。";
                    break;
                case GatewayRunState.HotRestarting:
                    badge = "平滑热重启";
                    headline = "正在应用新配置并重启反代网关…";
                    subtitle = "目标地址：http://127.0.0.1:" + snap.Port.ToString(CultureInfo.InvariantCulture) + "/";
                    break;
                case GatewayRunState.Stopping:
                    badge = "正在停止";
                    headline = "正在安全停止本地网关与签名子进程…";
                    subtitle = "正在释放监听端口并保存运行状态。";
                    break;
                case GatewayRunState.Stopped:
                    badge = "服务已停止";
                    headline = "本地反代网关当前处于停止状态";
                    subtitle = "点击下方「重新启动服务」或通过系统托盘菜单即可一键恢复运行。";
                    isStopped = true;
                    showBusyBar = false;
                    break;
                case GatewayRunState.Crashed:
                    badge = "启动遇到问题";
                    headline = string.IsNullOrEmpty(snap.Message) ? "网关服务未能正常启动" : snap.Message;
                    subtitle = "请查看下方实时诊断输出（如端口占用或首次离线缺少环境），修复后点击「重试启动」。";
                    isError = true;
                    showBusyBar = false;
                    break;
                default:
                    badge = "正在启动服务";
                    headline = "正在启动反代网关…";
                    subtitle = "正在预热本地 WAA 签名服务与账号池控制台 (127.0.0.1:" + snap.Port.ToString(CultureInfo.InvariantCulture) + ")…";
                    break;
            }

            string logText = !string.IsNullOrEmpty(snap.ErrorDetail) ? snap.ErrorDetail : joinedLogs;
            var payload = new Dictionary<string, object> {
                { "type", "splash_state" },
                { "theme", isLightTheme ? "light" : "dark" },
                { "badge", badge },
                { "headline", headline },
                { "subtitle", subtitle },
                { "logText", logText },
                { "isError", isError },
                { "isStopped", isStopped },
                { "showBusyBar", showBusyBar }
            };

            try {
                string json = new JavaScriptSerializer { MaxJsonLength = int.MaxValue }.Serialize(payload);
                webView.CoreWebView2.PostWebMessageAsJson(json);
            } catch (Exception) {}
        }

        private static string BuildSplashHtml(bool initialLight) {
            string initialThemeClass = initialLight ? "theme-light" : "theme-dark";
            return @"<!DOCTYPE html>
<html lang=""zh-CN"">
<head>
<meta charset=""utf-8"">
<meta name=""viewport"" content=""width=device-width,initial-scale=1"">
<title>AI Studio PG 反代 · 纯本地端 v1.0.0</title>
<style>
  :root {
    --bg: #0b0f19;
    --card-bg: rgba(17, 24, 39, 0.86);
    --card-border: rgba(99, 102, 241, 0.24);
    --text-main: #f8fafc;
    --text-sub: #94a3b8;
    --badge-bg: rgba(79, 70, 229, 0.18);
    --badge-fg: #a5b4fc;
    --badge-err-bg: rgba(239, 68, 68, 0.16);
    --badge-err-fg: #fca5a5;
    --log-bg: rgba(2, 6, 23, 0.78);
    --log-border: rgba(148, 163, 184, 0.16);
    --log-fg: #cbd5e1;
    --btn-sec-bg: rgba(30, 41, 59, 0.85);
    --btn-sec-fg: #e2e8f0;
    --btn-sec-border: rgba(148, 163, 184, 0.24);
    --track-bg: rgba(51, 65, 85, 0.55);
  }
  body.theme-light {
    --bg: #f8fafc;
    --card-bg: rgba(255, 255, 255, 0.92);
    --card-border: rgba(79, 70, 229, 0.18);
    --text-main: #0f172a;
    --text-sub: #475569;
    --badge-bg: rgba(79, 70, 229, 0.10);
    --badge-fg: #4f46e5;
    --badge-err-bg: rgba(239, 68, 68, 0.10);
    --badge-err-fg: #dc2626;
    --log-bg: #0f172a;
    --log-border: rgba(15, 23, 42, 0.18);
    --log-fg: #e2e8f0;
    --btn-sec-bg: #ffffff;
    --btn-sec-fg: #1e293b;
    --btn-sec-border: rgba(148, 163, 184, 0.42);
    --track-bg: rgba(203, 213, 225, 0.75);
  }
  * { box-sizing: border-box; user-select: none; }
  html, body {
    margin: 0; padding: 0; width: 100%; height: 100%;
    font-family: 'Segoe UI Variable Display', 'Microsoft YaHei UI', system-ui, sans-serif;
    background: var(--bg); color: var(--text-main);
    overflow: hidden;
  }
  body {
    display: flex; align-items: center; justify-content: center;
    background-image:
      radial-gradient(circle at 20% 18%, rgba(79, 70, 229, 0.16), transparent 44%),
      radial-gradient(circle at 82% 80%, rgba(14, 165, 233, 0.14), transparent 46%);
    padding: 24px;
  }
  .shell-card {
    width: min(660px, 100%);
    background: var(--card-bg);
    border: 1px solid var(--card-border);
    border-radius: 22px;
    padding: 34px 36px 30px;
    box-shadow: 0 24px 60px rgba(0, 0, 0, 0.26);
    backdrop-filter: blur(16px);
  }
  .brand-row {
    display: flex; align-items: center; gap: 16px; margin-bottom: 22px;
  }
  .logo-badge {
    width: 54px; height: 54px; border-radius: 15px; flex-shrink: 0;
    background: linear-gradient(135deg, #4f46e5 0%, #3b82f6 52%, #0ea5e9 100%);
    display: flex; align-items: center; justify-content: center;
    box-shadow: 0 10px 24px rgba(79, 70, 229, 0.34), inset 0 0 0 1.5px rgba(255, 255, 255, 0.28);
  }
  .brand-meta h1 {
    margin: 0; font-size: 20px; font-weight: 700; letter-spacing: 0.2px;
  }
  .brand-meta p {
    margin: 3px 0 0; font-size: 12.5px; color: var(--text-sub);
  }
  .step-badge {
    display: inline-flex; align-items: center; gap: 7px;
    padding: 5px 12px; border-radius: 999px;
    font-size: 12px; font-weight: 600;
    background: var(--badge-bg); color: var(--badge-fg);
    margin-bottom: 12px;
  }
  .step-badge.is-error {
    background: var(--badge-err-bg); color: var(--badge-err-fg);
  }
  .pulse-dot {
    width: 7px; height: 7px; border-radius: 50%;
    background: currentColor;
    animation: pulse 1.4s ease-in-out infinite;
  }
  @keyframes pulse {
    0%, 100% { opacity: 1; transform: scale(1); }
    50% { opacity: 0.38; transform: scale(0.82); }
  }
  .headline {
    margin: 0 0 8px; font-size: 18px; font-weight: 650; line-height: 1.4;
  }
  .subtitle {
    margin: 0 0 20px; font-size: 13.5px; color: var(--text-sub); line-height: 1.55;
  }
  .progress-track {
    width: 100%; height: 6px; border-radius: 999px;
    background: var(--track-bg); overflow: hidden;
    margin-bottom: 18px;
  }
  .progress-track.hidden { display: none; }
  .progress-bar {
    width: 42%; height: 100%; border-radius: 999px;
    background: linear-gradient(90deg, #4f46e5, #0ea5e9, #4f46e5);
    background-size: 200% 100%;
    animation: slide 1.55s ease-in-out infinite;
  }
  @keyframes slide {
    0% { transform: translateX(-105%); background-position: 0% 50%; }
    100% { transform: translateX(250%); background-position: 100% 50%; }
  }
  .log-box {
    display: none;
    user-select: text;
    width: 100%; max-height: 220px; min-height: 110px;
    overflow-y: auto;
    background: var(--log-bg); color: var(--log-fg);
    border: 1px solid var(--log-border);
    border-radius: 12px;
    padding: 12px 14px;
    font-family: 'Cascadia Mono', Consolas, 'Courier New', monospace;
    font-size: 12px; line-height: 1.55;
    white-space: pre-wrap; word-break: break-word;
    margin-bottom: 18px;
  }
  .log-box.visible { display: block; }
  .actions {
    display: none; gap: 10px; flex-wrap: wrap; margin-top: 6px;
  }
  .actions.visible { display: flex; }
  button {
    appearance: none; border: none; outline: none; cursor: pointer;
    border-radius: 10px; padding: 9px 16px;
    font-family: inherit; font-size: 13px; font-weight: 600;
    transition: transform 0.12s ease, opacity 0.15s ease;
  }
  button:active { transform: scale(0.98); }
  .btn-primary {
    background: linear-gradient(135deg, #4f46e5, #0ea5e9);
    color: #ffffff;
    box-shadow: 0 6px 18px rgba(79, 70, 229, 0.32);
  }
  .btn-secondary {
    background: var(--btn-sec-bg);
    color: var(--btn-sec-fg);
    border: 1px solid var(--btn-sec-border);
  }
</style>
</head>
<body class=""" + initialThemeClass + @""">
  <div class=""shell-card"">
    <div class=""brand-row"">
      <div class=""logo-badge"">
        <svg width=""30"" height=""30"" viewBox=""0 0 32 32"" fill=""none"">
          <path d=""M8.5 9.5A9.5 9.5 0 0 0 8.5 22.5"" stroke=""rgba(255,255,255,0.85)"" stroke-width=""2"" stroke-linecap=""round""/>
          <path d=""M23.5 9.5A9.5 9.5 0 0 1 23.5 22.5"" stroke=""rgba(255,255,255,0.85)"" stroke-width=""2"" stroke-linecap=""round""/>
          <path d=""M16 5.5C16.8 11.2 20.8 15.2 26.5 16C20.8 16.8 16.8 20.8 16 26.5C15.2 20.8 11.2 16.8 5.5 16C11.2 15.2 15.2 11.2 16 5.5Z"" fill=""#FFFFFF""/>
          <circle cx=""22.5"" cy=""8.5"" r=""1.6"" fill=""#E0F2FE""/>
        </svg>
      </div>
      <div class=""brand-meta"">
        <h1>AI Studio PG 反代 · 纯本地端 v1.0.0</h1>
        <p>纯本地运行（支持同局域网接入） · 多账号号池原生桌面端</p>
      </div>
    </div>

    <div id=""badge"" class=""step-badge"">
      <span class=""pulse-dot""></span>
      <span id=""badgeText"">正在启动服务</span>
    </div>

    <h2 id=""headline"" class=""headline"">正在启动反代网关…</h2>
    <p id=""subtitle"" class=""subtitle"">正在初始化本地网关与签名服务，就绪后将自动进入控制台。</p>

    <div id=""progressTrack"" class=""progress-track"">
      <div class=""progress-bar""></div>
    </div>

    <pre id=""logBox"" class=""log-box""></pre>

    <div id=""actionsRow"" class=""actions"">
      <button class=""btn-primary"" onclick=""sendAction('retry')"">重新启动服务</button>
      <button class=""btn-secondary"" onclick=""sendAction('open_logs')"">查看运行日志 (gateway.log)</button>
      <button class=""btn-secondary"" onclick=""sendAction('open_data')"">打开配置与数据目录</button>
    </div>
  </div>

  <script>
    function sendAction(act) {
      if (window.chrome && window.chrome.webview) {
        window.chrome.webview.postMessage({ action: act });
      }
    }
    function applySplashState(raw) {
      var d = typeof raw === 'string' ? JSON.parse(raw) : raw;
      if (!d || d.type !== 'splash_state') return;
      document.body.className = d.theme === 'light' ? 'theme-light' : 'theme-dark';
      var badge = document.getElementById('badge');
      var badgeText = document.getElementById('badgeText');
      badgeText.textContent = d.badge || '正在启动';
      if (d.isError) badge.classList.add('is-error');
      else badge.classList.remove('is-error');

      document.getElementById('headline').textContent = d.headline || '';
      document.getElementById('subtitle').textContent = d.subtitle || '';

      var track = document.getElementById('progressTrack');
      if (d.showBusyBar) track.classList.remove('hidden');
      else track.classList.add('hidden');

      var logBox = document.getElementById('logBox');
      if (d.logText && d.logText.length > 0) {
        logBox.textContent = d.logText;
        logBox.classList.add('visible');
        logBox.scrollTop = logBox.scrollHeight;
      } else {
        logBox.textContent = '';
        logBox.classList.remove('visible');
      }

      var actions = document.getElementById('actionsRow');
      if (d.isError || d.isStopped) actions.classList.add('visible');
      else actions.classList.remove('visible');
    }
    if (window.chrome && window.chrome.webview) {
      window.chrome.webview.addEventListener('message', function(ev) {
        applySplashState(ev.data);
      });
      sendAction('splash_ready');
    }
  </script>
</body>
</html>";
        }

        // ==================== System Tray & Context Menu ====================

        private void InitializeTray() {
            trayMenu = new ContextMenuStrip();

            var openConsoleItem = new ToolStripMenuItem("打开控制台");
            try {
                openConsoleItem.Font = new Font(trayMenu.Font, FontStyle.Bold);
            } catch (Exception) {}
            openConsoleItem.Click += delegate { RestoreFromTray(); };

            bool isAutoStart = IsAutoStartRegistered();
            var autoStartSubmenu = new ToolStripMenuItem("开机自动启动");

            trayAutoStartEnableItem = new ToolStripMenuItem("开启") {
                Checked = isAutoStart
            };
            trayAutoStartEnableItem.Click += delegate { SetAutoStartEnabled(true); };

            trayAutoStartDisableItem = new ToolStripMenuItem("关闭") {
                Checked = !isAutoStart
            };
            trayAutoStartDisableItem.Click += delegate { SetAutoStartEnabled(false); };

            autoStartSubmenu.DropDownItems.AddRange(new ToolStripItem[] {
                trayAutoStartEnableItem,
                trayAutoStartDisableItem
            });

            var closeActionSubmenu = new ToolStripMenuItem("关闭窗口时");

            trayCloseToTrayItem = new ToolStripMenuItem("最小化到托盘") {
                Checked = closeToTrayEnabled
            };
            trayCloseToTrayItem.Click += delegate { SetCloseToTrayEnabled(true); };

            trayCloseExitAppItem = new ToolStripMenuItem("直接退出程序") {
                Checked = !closeToTrayEnabled
            };
            trayCloseExitAppItem.Click += delegate { SetCloseToTrayEnabled(false); };

            closeActionSubmenu.DropDownItems.AddRange(new ToolStripItem[] {
                trayCloseToTrayItem,
                trayCloseExitAppItem
            });

            var createDesktopShortcutItem = new ToolStripMenuItem("创建桌面快捷方式");
            createDesktopShortcutItem.Click += delegate { CreateDesktopShortcut(); };

            var exitAppItem = new ToolStripMenuItem("退出程序");
            exitAppItem.Click += async delegate { await PerformExplicitExitAsync(); };

            trayMenu.Items.AddRange(new ToolStripItem[] {
                openConsoleItem,
                autoStartSubmenu,
                closeActionSubmenu,
                createDesktopShortcutItem,
                new ToolStripSeparator(),
                exitAppItem
            });

            trayMenu.Opening += delegate {
                RefreshAutoStartMenuChecks();
                RefreshCloseBehaviorMenuChecks();
            };

            trayIcon = new NotifyIcon {
                Icon = trayBaseIcon ?? windowIcon ?? SystemIcons.Application,
                Text = AppTitle,
                ContextMenuStrip = trayMenu,
                Visible = true
            };
            trayIcon.MouseDoubleClick += delegate(object s, MouseEventArgs args) {
                if (args.Button == MouseButtons.Left) {
                    RestoreFromTray();
                }
            };
        }

        private void UpdateWindowAndTrayChrome() {
            if (IsDisposed) return;

            GatewayRunState st = supervisor.State;
            int port = supervisor.CurrentPort;
            string portStr = port.ToString(CultureInfo.InvariantCulture);

            string statusText;
            string windowTitle;
            Color badgeDotColor;

            switch (st) {
                case GatewayRunState.Running:
                    statusText = "运行中 (127.0.0.1:" + portStr + ")";
                    windowTitle = AppTitle + "  ·  127.0.0.1:" + portStr;
                    badgeDotColor = Color.FromArgb(0x10, 0xB9, 0x81); // Emerald
                    break;
                case GatewayRunState.PreparingEnvironment:
                    statusText = "首次运行配置环境中…";
                    windowTitle = AppTitle + "  ·  正在初始化环境";
                    badgeDotColor = Color.FromArgb(0x0E, 0xA5, 0xE9); // Cyan-Blue
                    break;
                case GatewayRunState.Starting:
                    statusText = "正在启动…";
                    windowTitle = AppTitle;
                    badgeDotColor = Color.FromArgb(0xF5, 0x9E, 0x0B); // Amber
                    break;
                case GatewayRunState.HotRestarting:
                    statusText = "正在平滑重启…";
                    windowTitle = AppTitle + "  ·  正在重启";
                    badgeDotColor = Color.FromArgb(0xF5, 0x9E, 0x0B);
                    break;
                case GatewayRunState.Stopping:
                    statusText = "正在停止…";
                    windowTitle = AppTitle;
                    badgeDotColor = Color.FromArgb(0xF5, 0x9E, 0x0B);
                    break;
                case GatewayRunState.Crashed:
                    statusText = "异常已停止";
                    windowTitle = AppTitle + "  ·  异常已停止";
                    badgeDotColor = Color.FromArgb(0xEF, 0x44, 0x44); // Red
                    break;
                default:
                    statusText = "已停止";
                    windowTitle = AppTitle + "  ·  已停止";
                    badgeDotColor = Color.FromArgb(0x94, 0xA3, 0xB8); // Slate
                    break;
            }

            Text = windowTitle;

            if (trayIcon != null) {
                string tooltip = AppTitle + " - " + statusText;
                trayIcon.Text = tooltip.Length > 63 ? tooltip.Substring(0, 63) : tooltip;
                UpdateBadgedTrayIcon(badgeDotColor);
            }
        }

        private void UpdateBadgedTrayIcon(Color dotColor) {
            if (trayBaseIcon == null || trayIcon == null) return;
            try {
                using (var bmp = new Bitmap(32, 32))
                using (Graphics g = Graphics.FromImage(bmp)) {
                    g.SmoothingMode = SmoothingMode.AntiAlias;
                    g.DrawIcon(trayBaseIcon, new Rectangle(0, 0, 32, 32));
                    using (var ringBrush = new SolidBrush(Color.FromArgb(240, 11, 15, 25))) {
                        g.FillEllipse(ringBrush, 19, 19, 12, 12);
                    }
                    using (var dotBrush = new SolidBrush(dotColor)) {
                        g.FillEllipse(dotBrush, 21, 21, 8, 8);
                    }

                    IntPtr hIcon = bmp.GetHicon();
                    try {
                        using (Icon wrapped = Icon.FromHandle(hIcon)) {
                            Icon cloned = (Icon)wrapped.Clone();
                            Icon old = currentBadgedTrayIcon;
                            currentBadgedTrayIcon = cloned;
                            trayIcon.Icon = cloned;
                            if (old != null) old.Dispose();
                        }
                    } finally {
                        DestroyIcon(hIcon);
                    }
                }
            } catch (Exception) {}
        }

        private void TriggerStartOrRestartFromUi(bool forceRestart) {
            if (webViewInitialized && !showingSplashSurface) {
                ShowSplashSurface();
            }
            Task.Run(async delegate {
                if (forceRestart) {
                    await supervisor.RestartGatewayAsync().ConfigureAwait(false);
                } else {
                    await supervisor.StartGatewayAsync().ConfigureAwait(false);
                }
            });
        }

        // ==================== AutoStart, Desktop Shortcut & Explorer Helpers ====================

        private static string GetCurrentExecutablePath() {
            try {
                string path = Application.ExecutablePath;
                if (!string.IsNullOrWhiteSpace(path)) {
                    return NormalizeLongPath(path);
                }
            } catch (Exception) {}
            try {
                return NormalizeLongPath(Assembly.GetEntryAssembly().Location);
            } catch (Exception) {
                return "";
            }
        }

        private static string NormalizeLongPath(string path) {
            if (string.IsNullOrWhiteSpace(path)) return "";
            string full = Path.GetFullPath(path.Trim().Trim('"'));
            var sb = new StringBuilder(Math.Max(260, full.Length + 64));
            uint len = GetLongPathName(full, sb, (uint)sb.Capacity);
            if (len > sb.Capacity) {
                sb = new StringBuilder((int)len + 1);
                len = GetLongPathName(full, sb, (uint)sb.Capacity);
            }
            return (len > 0 && len < sb.Capacity) ? sb.ToString() : full;
        }

        private static bool IsAutoStartRegistered() {
            try {
                string exePath = GetCurrentExecutablePath();
                if (string.IsNullOrEmpty(exePath)) return false;

                using (RegistryKey key = Registry.CurrentUser.OpenSubKey(AutoStartRunSubKey, false)) {
                    if (key == null) return false;
                    string raw = key.GetValue(AutoStartValueName) as string;
                    if (string.IsNullOrWhiteSpace(raw)) return false;

                    string trimmed = raw.Trim();
                    string regExe = "";
                    if (trimmed.StartsWith("\"", StringComparison.Ordinal)) {
                        int closeQuote = trimmed.IndexOf('"', 1);
                        if (closeQuote > 1) regExe = trimmed.Substring(1, closeQuote - 1);
                    } else {
                        int space = trimmed.IndexOf(' ');
                        regExe = space > 0 ? trimmed.Substring(0, space) : trimmed;
                    }
                    if (string.IsNullOrEmpty(regExe)) return false;
                    return string.Equals(
                        NormalizeLongPath(regExe),
                        exePath,
                        StringComparison.OrdinalIgnoreCase);
                }
            } catch (Exception) {
                return false;
            }
        }

        private void RefreshAutoStartMenuChecks() {
            bool isAutoStart = IsAutoStartRegistered();
            if (trayAutoStartEnableItem != null) {
                trayAutoStartEnableItem.Checked = isAutoStart;
            }
            if (trayAutoStartDisableItem != null) {
                trayAutoStartDisableItem.Checked = !isAutoStart;
            }
        }

        private void SetAutoStartEnabled(bool wantEnabled) {
            try {
                string exePath = GetCurrentExecutablePath();
                using (RegistryKey key = Registry.CurrentUser.CreateSubKey(AutoStartRunSubKey)) {
                    if (key == null) throw new InvalidOperationException("无法打开注册表启动项。");
                    if (wantEnabled) {
                        string cmd = "\"" + exePath + "\" --autostart";
                        key.SetValue(AutoStartValueName, cmd, RegistryValueKind.String);
                        ShowTrayBalloon(AppTitle, "已开启开机自动启动（开机后将静默驻留系统托盘并自动运行网关）。", ToolTipIcon.Info);
                    } else {
                        if (key.GetValue(AutoStartValueName) != null) {
                            key.DeleteValue(AutoStartValueName, false);
                        }
                        ShowTrayBalloon(AppTitle, "已关闭开机自动启动。", ToolTipIcon.Info);
                    }
                }
            } catch (Exception ex) {
                MessageBox.Show(this, "更新开机自启设置失败：" + ex.Message, AppTitle, MessageBoxButtons.OK, MessageBoxIcon.Warning);
            } finally {
                RefreshAutoStartMenuChecks();
            }
        }

        private string GetDesktopShellPrefsPath() {
            return Path.Combine(dataDir, "desktop_shell_prefs.json");
        }

        private Dictionary<string, object> LoadDesktopShellPrefsDict() {
            try {
                string path = GetDesktopShellPrefsPath();
                if (File.Exists(path)) {
                    string raw = File.ReadAllText(path, Encoding.UTF8);
                    if (!string.IsNullOrWhiteSpace(raw)) {
                        var dict = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(raw);
                        if (dict != null) {
                            return dict;
                        }
                    }
                }
            } catch (Exception) {}
            return new Dictionary<string, object>();
        }

        private void SaveDesktopShellPrefsDict(Dictionary<string, object> dict) {
            Directory.CreateDirectory(dataDir);
            string path = GetDesktopShellPrefsPath();
            string json = new JavaScriptSerializer().Serialize(dict ?? new Dictionary<string, object>());
            File.WriteAllText(path, json, new UTF8Encoding(false));
        }

        private static bool ReadPrefsBool(Dictionary<string, object> dict, string key, bool fallback) {
            object val;
            if (dict != null && dict.TryGetValue(key, out val) && val != null) {
                try { return Convert.ToBoolean(val, CultureInfo.InvariantCulture); } catch (Exception) {}
            }
            return fallback;
        }

        private static int ReadPrefsInt(Dictionary<string, object> dict, string key, int fallback) {
            object val;
            if (dict != null && dict.TryGetValue(key, out val) && val != null) {
                try { return Convert.ToInt32(val, CultureInfo.InvariantCulture); } catch (Exception) {}
            }
            return fallback;
        }

        private static int ReadPrefsIntOptional(Dictionary<string, object> dict, string key, out bool present) {
            object val;
            if (dict != null && dict.TryGetValue(key, out val) && val != null) {
                try {
                    int parsed = Convert.ToInt32(val, CultureInfo.InvariantCulture);
                    present = true;
                    return parsed;
                } catch (Exception) {}
            }
            present = false;
            return 0;
        }

        private bool LoadCloseToTrayPreference() {
            return ReadPrefsBool(LoadDesktopShellPrefsDict(), "close_to_tray", true);
        }

        private void SaveCloseToTrayPreference(bool wantCloseToTray) {
            Dictionary<string, object> dict = LoadDesktopShellPrefsDict();
            dict["close_to_tray"] = wantCloseToTray;
            SaveDesktopShellPrefsDict(dict);
        }

        private void RefreshCloseBehaviorMenuChecks() {
            if (trayCloseToTrayItem != null) {
                trayCloseToTrayItem.Checked = closeToTrayEnabled;
            }
            if (trayCloseExitAppItem != null) {
                trayCloseExitAppItem.Checked = !closeToTrayEnabled;
            }
        }

        private void SetCloseToTrayEnabled(bool wantCloseToTray) {
            closeToTrayEnabled = wantCloseToTray;
            try {
                SaveCloseToTrayPreference(wantCloseToTray);
                if (wantCloseToTray) {
                    ShowTrayBalloon(AppTitle, "已设置关闭窗口时：最小化到系统托盘后台运行。", ToolTipIcon.Info);
                } else {
                    ShowTrayBalloon(AppTitle, "已设置关闭窗口时：直接退出程序并关闭反代服务。", ToolTipIcon.Info);
                }
            } catch (Exception ex) {
                MessageBox.Show(this, "保存关闭窗口行为设置失败：" + ex.Message, AppTitle, MessageBoxButtons.OK, MessageBoxIcon.Warning);
            } finally {
                RefreshCloseBehaviorMenuChecks();
            }
        }

        private void CreateDesktopShortcut() {
            try {
                string desktopDir = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
                if (string.IsNullOrWhiteSpace(desktopDir) || !Directory.Exists(desktopDir)) {
                    throw new DirectoryNotFoundException("未找到当前用户的桌面目录。");
                }

                string lnkPath = Path.Combine(desktopDir, "AI Studio PG 反代.lnk");
                string exePath = GetCurrentExecutablePath();

                Type shellType = Type.GetTypeFromProgID("WScript.Shell");
                if (shellType == null) {
                    throw new InvalidOperationException("系统缺少 WScript.Shell COM 组件。");
                }

                dynamic shell = Activator.CreateInstance(shellType);
                try {
                    dynamic shortcut = shell.CreateShortcut(lnkPath);
                    try {
                        shortcut.TargetPath = exePath;
                        shortcut.WorkingDirectory = appRoot;
                        shortcut.Description = "AI Studio PG 反代 · 纯本地端 v1.0.0（纯本地多账号号池反代桌面端）";
                        shortcut.IconLocation = exePath + ",0";
                        shortcut.Save();
                    } finally {
                        if (shortcut != null && Marshal.IsComObject(shortcut)) {
                            Marshal.FinalReleaseComObject(shortcut);
                        }
                    }
                } finally {
                    if (shell != null && Marshal.IsComObject(shell)) {
                        Marshal.FinalReleaseComObject(shell);
                    }
                }

                ShowTrayBalloon(AppTitle, "已在桌面创建「AI Studio PG 反代」快捷方式。", ToolTipIcon.Info);
            } catch (Exception ex) {
                MessageBox.Show(this, "创建桌面快捷方式失败：" + ex.Message, AppTitle, MessageBoxButtons.OK, MessageBoxIcon.Warning);
            }
        }

        private void OpenConfigAndDataDirectory() {
            try {
                Directory.CreateDirectory(dataDir);
                string rootPrefix = appRoot.TrimEnd('\\', '/') + "\\";
                string targetFolder = dataDir.StartsWith(rootPrefix, StringComparison.OrdinalIgnoreCase)
                    ? appRoot
                    : dataDir;

                using (Process.Start(new ProcessStartInfo("explorer.exe", "\"" + targetFolder + "\"") { UseShellExecute = true })) {}
            } catch (Exception ex) {
                MessageBox.Show(this, "打开目录失败：" + ex.Message, AppTitle, MessageBoxButtons.OK, MessageBoxIcon.Warning);
            }
        }

        private void OpenGatewayLogFile() {
            string logPath = Path.Combine(dataDir, "gateway.log");
            if (!File.Exists(logPath)) {
                MessageBox.Show(
                    this,
                    "尚未生成日志文件：\n" + logPath + "\n\n网关启动运行后会自动写入该日志。",
                    AppTitle,
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Information);
                return;
            }

            try {
                using (Process.Start(new ProcessStartInfo(logPath) { UseShellExecute = true })) {}
            } catch (Win32Exception) {
                try {
                    using (Process.Start(new ProcessStartInfo("notepad.exe", "\"" + logPath + "\"") { UseShellExecute = true })) {}
                } catch (Exception ex) {
                    MessageBox.Show(this, "打开日志文件失败：" + ex.Message, AppTitle, MessageBoxButtons.OK, MessageBoxIcon.Warning);
                }
            } catch (Exception ex) {
                MessageBox.Show(this, "打开日志文件失败：" + ex.Message, AppTitle, MessageBoxButtons.OK, MessageBoxIcon.Warning);
            }
        }

        // ==================== Tray Hide / Restore / Single-Instance Signal / Clean Exit ====================

        private void RegisterSingleInstanceShowSignal() {
            if (showWindowEvent == null) return;
            try {
                showWindowWaitRegistration = ThreadPool.RegisterWaitForSingleObject(
                    showWindowEvent,
                    delegate {
                        PostToUi(RestoreFromTray);
                    },
                    null,
                    -1,
                    false);
            } catch (Exception) {}
        }

        private void HideToTray(bool showBalloonIfFirstTime) {
            CaptureCurrentWindowPlacement();
            PersistWindowPlacementPreference();
            ShowInTaskbar = false;
            Hide();
            if (showBalloonIfFirstTime && !shownMinimizeBalloonOnce) {
                shownMinimizeBalloonOnce = true;
                ShowTrayBalloon(
                    AppTitle + " 仍在后台运行",
                    "网关服务继续在后台提供 API 接口，双击托盘图标可恢复主窗口；右键托盘图标可在「关闭窗口时」切换为直接退出。",
                    ToolTipIcon.Info);
            }
        }

        private async void RestoreFromTray() {
            if (IsDisposed) return;
            allowVisible = true;
            ShowInTaskbar = true;
            if (!Visible) {
                Show();
            }
            FormWindowState desiredState = lastWasMaximized ? FormWindowState.Maximized : FormWindowState.Normal;
            if (WindowState == FormWindowState.Minimized || WindowState != desiredState) {
                WindowState = desiredState;
            }
            Activate();
            BringToFront();
            try { SetForegroundWindow(Handle); } catch (Exception) {}

            await EnsureWebViewInitializedAsync();
        }

        private void ShowTrayBalloon(string title, string text, ToolTipIcon icon) {
            if (trayIcon == null || IsDisposed || string.IsNullOrWhiteSpace(text)) return;
            try {
                trayIcon.ShowBalloonTip(3200, title ?? AppTitle, text, icon);
            } catch (Exception) {}
        }

        private void OnFormClosing(object sender, FormClosingEventArgs e) {
            CaptureCurrentWindowPlacement();
            PersistWindowPlacementPreference();

            if (!explicitExit && e.CloseReason == CloseReason.UserClosing) {
                if (closeToTrayEnabled) {
                    e.Cancel = true;
                    HideToTray(true);
                    return;
                }
                e.Cancel = true;
                if (!exitInProgress) {
                    BeginInvoke(new Action(async delegate {
                        await PerformExplicitExitAsync();
                    }));
                }
                return;
            }

            if (!exitInProgress) {
                // Windows logoff / shutdown / Task Manager close: synchronously terminate child tree & release JobObject
                supervisor.StopGatewayImmediate();
            }
        }

        private async Task PerformExplicitExitAsync() {
            if (exitInProgress) return;
            CaptureCurrentWindowPlacement();
            PersistWindowPlacementPreference();
            exitInProgress = true;
            explicitExit = true;

            try {
                if (trayIcon != null) {
                    trayIcon.Visible = false;
                }
                ShowInTaskbar = false;
                Hide();
            } catch (Exception) {}

            try {
                await Task.Run(() => supervisor.StopGatewayAsync());
            } catch (Exception) {}

            CleanupAllResources();
            try { Close(); } catch (Exception) {}
            Application.Exit();
        }

        private void PostToUi(Action action) {
            if (action == null || IsDisposed) return;
            try {
                if (InvokeRequired) {
                    if (IsHandleCreated && !IsDisposed) {
                        BeginInvoke(action);
                    }
                } else {
                    action();
                }
            } catch (InvalidOperationException) {}
        }

        private void CleanupAllResources() {
            if (Interlocked.Exchange(ref cleanupOnce, 1) != 0) return;

            try { SystemEvents.UserPreferenceChanged -= OnSystemUserPreferenceChanged; } catch (Exception) {}
            try {
                if (showWindowWaitRegistration != null) {
                    showWindowWaitRegistration.Unregister(null);
                    showWindowWaitRegistration = null;
                }
            } catch (Exception) {}

            try {
                supervisor.StateChanged -= OnSupervisorStateChanged;
                supervisor.ProgressLineReceived -= OnSupervisorProgressLine;
                supervisor.GatewayReady -= OnSupervisorGatewayReady;
                supervisor.HotRestartRequested -= OnSupervisorHotRestartRequested;
                supervisor.Dispose();
            } catch (Exception) {}

            try {
                if (trayIcon != null) {
                    trayIcon.Visible = false;
                    trayIcon.Dispose();
                    trayIcon = null;
                }
            } catch (Exception) {}

            try {
                if (trayMenu != null) {
                    trayMenu.Dispose();
                    trayMenu = null;
                }
            } catch (Exception) {}

            try { if (currentBadgedTrayIcon != null) currentBadgedTrayIcon.Dispose(); } catch (Exception) {}
            try { if (trayBaseIcon != null) trayBaseIcon.Dispose(); } catch (Exception) {}
            try { if (windowIcon != null) windowIcon.Dispose(); } catch (Exception) {}
        }
    }
}
