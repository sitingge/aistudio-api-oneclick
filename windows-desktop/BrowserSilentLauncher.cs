using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Net.Http;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32;

namespace AiStudioPgProxy {
    /// <summary>
    /// Smart silent browser launcher and extension installation guide helper.
    /// Ensures local browser extensions reconnect silently in the background with zero unwanted web tabs.
    /// </summary>
    internal static class BrowserSilentLauncher {
        public const string ChromiumExtensionId = "pofkahaefknkpngnlamncaghpekkdola";
        public const string FirefoxExtensionId = "aistudio-pg-cookie-sync@aistudio-api.local";
        public const string AiStudioPgUrl = "https://aistudio.google.com/prompts/new_chat";

        private const int SwMinimize = 6;

        private delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

        [DllImport("user32.dll")]
        private static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        private static extern int GetClassName(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);

        [DllImport("user32.dll")]
        private static extern bool IsWindowVisible(IntPtr hWnd);

        [DllImport("user32.dll")]
        private static extern bool IsIconic(IntPtr hWnd);

        [DllImport("user32.dll")]
        private static extern bool ShowWindowAsync(IntPtr hWnd, int nCmdShow);

        [DllImport("user32.dll")]
        private static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

        private sealed class DiscoveredBrowserProfile {
            public string ProfileKey;
            public string BrowserFamily;
            public string BrowserDisplayName;
            public string ProfileDirOrName;
            public string ExecutablePath;
        }

        public static async Task TrySilentAutoLaunchAsync(string appRoot, string dataDir, int port) {
            try {
                await Task.Delay(5000).ConfigureAwait(false);

                if (ShouldSkipByKeepaliveOverride(dataDir)) {
                    return;
                }
                if (ShouldSkipByLauncherPrefs(dataDir)) {
                    return;
                }

                if (await IsExtensionAlreadyConnectedAsync(port).ConfigureAwait(false)) {
                    return;
                }

                bool? apiHandled = await TryBackendSilentLaunchApiAsync(port).ConfigureAwait(false);
                if (apiHandled == true) {
                    return;
                }

                LaunchLocalProfilesSilently(appRoot, dataDir);
            } catch (Exception) {
                // Silent background helper must never crash or disturb the desktop shell.
            }
        }

        public static async Task<string> ManualSilentLaunchAsync(string appRoot, string dataDir, int port) {
            try {
                if (await IsExtensionAlreadyConnectedAsync(port).ConfigureAwait(false)) {
                    return "浏览器保活扩展当前已在线连接，无需重复拉起。";
                }

                bool? apiHandled = await TryBackendSilentLaunchApiAsync(port).ConfigureAwait(false);
                if (apiHandled == true) {
                    return "已通过本机网关静默拉起已启用扩展的浏览器（无额外网页标签）。";
                }

                List<string> launched = LaunchLocalProfilesSilently(appRoot, dataDir);
                if (launched.Count > 0) {
                    return "已在后台静默启动浏览器配置：" + string.Join("、", launched);
                }
                return "未检测到已安装保活扩展（且开启自动拉起）的浏览器配置，请先在托盘菜单安装扩展。";
            } catch (Exception ex) {
                return "静默拉起浏览器时遇到异常：" + ex.Message;
            }
        }

        private static bool ShouldSkipByKeepaliveOverride(string dataDir) {
            string path = Path.Combine(dataDir, "keepalive_override.json");
            Dictionary<string, object> dict = TryReadJsonObject(path);
            if (dict == null) return false;

            if (ReadBool(dict, "allow_direct_rotate", false)) {
                return true;
            }

            object modeObj;
            if (dict.TryGetValue("browser_mode", out modeObj) && modeObj != null) {
                if (modeObj is bool && !(bool)modeObj) {
                    return true;
                }
                string modeStr = Convert.ToString(modeObj, CultureInfo.InvariantCulture) ?? "";
                if (string.Equals(modeStr.Trim(), "off", StringComparison.OrdinalIgnoreCase)) {
                    return true;
                }
            }
            return false;
        }

        private static bool ShouldSkipByLauncherPrefs(string dataDir) {
            string path = Path.Combine(dataDir, "launcher_prefs.json");
            Dictionary<string, object> dict = TryReadJsonObject(path);
            if (dict == null) return false;

            string consent = ReadString(dict, "consent", "").Trim();
            return string.Equals(consent, "declined", StringComparison.OrdinalIgnoreCase);
        }

        private static async Task<bool> IsExtensionAlreadyConnectedAsync(int port) {
            if (port <= 0) return false;
            string url = "http://127.0.0.1:" + port.ToString(CultureInfo.InvariantCulture) + "/pool/extension/status";
            try {
                using (var handler = new HttpClientHandler { UseProxy = false })
                using (var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(3) }) {
                    HttpResponseMessage resp = await client.GetAsync(url).ConfigureAwait(false);
                    if (!resp.IsSuccessStatusCode) return false;
                    string body = await resp.Content.ReadAsStringAsync().ConfigureAwait(false);
                    Dictionary<string, object> dict = DeserializeJsonObject(body);
                    return dict != null && ReadBool(dict, "connected", false);
                }
            } catch (Exception) {
                return false;
            }
        }

        /// <summary>
        /// Calls POST /api/desktop/browsers/launch-silent with {"silent": true}.
        /// Returns true if handled (either >=1 profile launched silently, or all discovered profiles were intentionally skipped),
        /// or false if fallback local profile inspection should run (e.g. non-2xx when running plain main.py, or empty launched).
        /// </summary>
        private static async Task<bool?> TryBackendSilentLaunchApiAsync(int port) {
            if (port <= 0) return false;
            string url = "http://127.0.0.1:" + port.ToString(CultureInfo.InvariantCulture) + "/api/desktop/browsers/launch-silent";
            try {
                using (var handler = new HttpClientHandler { UseProxy = false })
                using (var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(6) })
                using (var content = new StringContent("{\"silent\":true}", Encoding.UTF8, "application/json")) {
                    HttpResponseMessage resp = await client.PostAsync(url, content).ConfigureAwait(false);
                    if (!resp.IsSuccessStatusCode) {
                        return false;
                    }
                    string body = await resp.Content.ReadAsStringAsync().ConfigureAwait(false);
                    Dictionary<string, object> dict = DeserializeJsonObject(body);
                    if (dict == null || !ReadBool(dict, "ok", false)) return false;

                    int launchedCount = CountListItems(dict, "launched");
                    if (launchedCount > 0) {
                        return true;
                    }
                    int skippedCount = CountListItems(dict, "skipped");
                    int alreadyOpenCount = CountListItems(dict, "already_open");
                    if (skippedCount > 0 || alreadyOpenCount > 0) {
                        // All installed profiles were either intentionally disabled or already have an open window.
                        return true;
                    }
                    return false;
                }
            } catch (Exception) {
                return false;
            }
        }

        private static List<string> LaunchLocalProfilesSilently(string appRoot, string dataDir) {
            var launchedLabels = new List<string>();
            HashSet<string> disabledKeys = LoadDisabledProfileKeys(dataDir);
            List<DiscoveredBrowserProfile> profiles = DiscoverInstalledExtensionProfiles(appRoot);

            foreach (DiscoveredBrowserProfile prof in profiles) {
                if (disabledKeys.Contains(prof.ProfileKey) || disabledKeys.Contains(prof.ProfileDirOrName)) {
                    continue;
                }
                if (string.IsNullOrEmpty(prof.ExecutablePath) || !File.Exists(prof.ExecutablePath)) {
                    continue;
                }
                if (!IsSafeProfileArgument(prof.ProfileDirOrName)) {
                    continue;
                }

                try {
                    bool isFirefox = string.Equals(prof.BrowserFamily, "firefox", StringComparison.OrdinalIgnoreCase);
                    string winClass = isFirefox ? "MozillaWindowClass" : "Chrome_WidgetWin_1";
                    string expectedProc = isFirefox
                        ? "firefox"
                        : (string.Equals(prof.BrowserFamily, "edge", StringComparison.OrdinalIgnoreCase) ? "msedge" : "chrome");
                    if (HasOpenBrowserWindow(winClass, expectedProc)) {
                        continue;
                    }
                    HashSet<IntPtr> preBrowserWindows = SnapshotBrowserWindows(winClass);
                    string args;
                    if (isFirefox) {
                        // Open clean about:blank calmly for 3.5s before minimizing so users clearly see a harmless blank browser window.
                        args = "-P \"" + prof.ProfileDirOrName + "\" about:blank";
                    } else {
                        // Upstream MV3 extension/manifest.json has no "background" permission, so
                        // "--no-startup-window" exits immediately; open a clean about:blank window calmly for 3.5s before minimizing.
                        args = "--profile-directory=\"" + prof.ProfileDirOrName + "\" --new-window about:blank";
                    }

                    var psi = new ProcessStartInfo {
                        FileName = prof.ExecutablePath,
                        Arguments = args,
                        UseShellExecute = false,
                        CreateNoWindow = false,
                        WindowStyle = ProcessWindowStyle.Normal
                    };
                    using (Process.Start(psi)) {}
                    if (preBrowserWindows != null) {
                        Task.Run(() => MinimizeNewBrowserWindowsAsync(preBrowserWindows, winClass, expectedProc));
                    }
                    launchedLabels.Add(prof.BrowserDisplayName + " (" + prof.ProfileDirOrName + ")");
                } catch (Exception) {}
            }

            return launchedLabels;
        }

        private static HashSet<string> LoadDisabledProfileKeys(string dataDir) {
            var disabled = new HashSet<string>(StringComparer.OrdinalIgnoreCase);

            // 1. Check data\browser_profiles.json (supports dict keyed by profileKey, "profiles" map/list, or "disabled_profiles" list)
            Dictionary<string, object> bpDict = TryReadJsonObject(Path.Combine(dataDir, "browser_profiles.json"));
            if (bpDict != null) {
                CollectDisabledFromProfileContainer(bpDict, disabled);
                object nestedProfiles;
                if (bpDict.TryGetValue("profiles", out nestedProfiles) && nestedProfiles != null) {
                    var asDict = nestedProfiles as Dictionary<string, object>;
                    if (asDict != null) {
                        CollectDisabledFromProfileContainer(asDict, disabled);
                    } else {
                        var asList = nestedProfiles as IEnumerable;
                        if (asList != null && !(nestedProfiles is string)) {
                            foreach (object item in asList) {
                                var itemDict = item as Dictionary<string, object>;
                                if (itemDict == null) continue;
                                if (!ReadBool(itemDict, "auto_launch", ReadBool(itemDict, "autoLaunch", true))) {
                                    string pk = ReadString(itemDict, "profile_key", ReadString(itemDict, "profileKey", ""));
                                    if (!string.IsNullOrWhiteSpace(pk)) disabled.Add(pk.Trim());
                                }
                            }
                        }
                    }
                }
            }

            // 2. Also respect data\launcher_prefs.json ("disabled_profiles": ["edge:Default", ...])
            Dictionary<string, object> prefsDict = TryReadJsonObject(Path.Combine(dataDir, "launcher_prefs.json"));
            if (prefsDict != null) {
                CollectStringArrayIntoSet(prefsDict, "disabled_profiles", disabled);
            }

            return disabled;
        }

        private static void CollectDisabledFromProfileContainer(Dictionary<string, object> container, HashSet<string> disabled) {
            CollectStringArrayIntoSet(container, "disabled_profiles", disabled);
            foreach (KeyValuePair<string, object> kv in container) {
                if (string.Equals(kv.Key, "profiles", StringComparison.OrdinalIgnoreCase) ||
                    string.Equals(kv.Key, "disabled_profiles", StringComparison.OrdinalIgnoreCase)) {
                    continue;
                }
                if (kv.Value is bool && !(bool)kv.Value) {
                    disabled.Add(kv.Key);
                    continue;
                }
                var sub = kv.Value as Dictionary<string, object>;
                if (sub != null) {
                    if (!ReadBool(sub, "auto_launch", ReadBool(sub, "autoLaunch", true))) {
                        disabled.Add(kv.Key);
                        string innerKey = ReadString(sub, "profile_key", ReadString(sub, "profileKey", ""));
                        if (!string.IsNullOrWhiteSpace(innerKey)) disabled.Add(innerKey.Trim());
                    }
                }
            }
        }

        private static void CollectStringArrayIntoSet(Dictionary<string, object> dict, string key, HashSet<string> target) {
            object val;
            if (!dict.TryGetValue(key, out val) || val == null || val is string) return;
            var enumerable = val as IEnumerable;
            if (enumerable == null) return;
            foreach (object item in enumerable) {
                string s = Convert.ToString(item, CultureInfo.InvariantCulture);
                if (!string.IsNullOrWhiteSpace(s)) target.Add(s.Trim());
            }
        }

        private static List<DiscoveredBrowserProfile> DiscoverInstalledExtensionProfiles(string appRoot) {
            var results = new List<DiscoveredBrowserProfile>();

            // 1. Discover Firefox profiles (%APPDATA%\Mozilla\Firefox\profiles.ini)
            string ffExe = FindBrowserExecutable("firefox");
            if (!string.IsNullOrEmpty(ffExe)) {
                DiscoverFirefoxProfiles(results, ffExe);
            }

            // 2. Discover Microsoft Edge & Google Chrome profiles
            string unpackedExtDir = Path.Combine(appRoot, "extension");
            string localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);

            string edgeExe = FindBrowserExecutable("edge");
            if (!string.IsNullOrEmpty(edgeExe)) {
                DiscoverChromiumProfiles(
                    results,
                    "edge",
                    "Microsoft Edge",
                    Path.Combine(localAppData, @"Microsoft\Edge\User Data"),
                    edgeExe,
                    unpackedExtDir);
            }

            string chromeExe = FindBrowserExecutable("chrome");
            if (!string.IsNullOrEmpty(chromeExe)) {
                DiscoverChromiumProfiles(
                    results,
                    "chrome",
                    "Google Chrome",
                    Path.Combine(localAppData, @"Google\Chrome\User Data"),
                    chromeExe,
                    unpackedExtDir);
            }

            return results;
        }

        private static void DiscoverFirefoxProfiles(List<DiscoveredBrowserProfile> results, string ffExe) {
            try {
                string ffRoot = Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
                    @"Mozilla\Firefox");
                string profilesIni = Path.Combine(ffRoot, "profiles.ini");
                if (!File.Exists(profilesIni)) return;

                string[] lines = File.ReadAllLines(profilesIni, Encoding.UTF8);
                string curName = null;
                string curPath = null;
                bool curRelative = true;

                Action flushSection = delegate {
                    if (string.IsNullOrWhiteSpace(curName) || string.IsNullOrWhiteSpace(curPath)) return;
                    string resolvedDir = curRelative
                        ? Path.Combine(ffRoot, curPath.Replace('/', '\\'))
                        : curPath;
                    if (!Directory.Exists(resolvedDir)) return;

                    if (FirefoxProfileHasExtension(resolvedDir)) {
                        results.Add(new DiscoveredBrowserProfile {
                            ProfileKey = "firefox:" + curName.Trim(),
                            BrowserFamily = "firefox",
                            BrowserDisplayName = "Firefox",
                            ProfileDirOrName = curName.Trim(),
                            ExecutablePath = ffExe
                        });
                    }
                };

                for (int i = 0; i < lines.Length; i++) {
                    string line = lines[i].Trim();
                    if (line.StartsWith("[", StringComparison.Ordinal) && line.EndsWith("]", StringComparison.Ordinal)) {
                        flushSection();
                        curName = null;
                        curPath = null;
                        curRelative = true;
                        continue;
                    }
                    int eq = line.IndexOf('=');
                    if (eq <= 0) continue;
                    string k = line.Substring(0, eq).Trim();
                    string v = line.Substring(eq + 1).Trim();
                    if (string.Equals(k, "Name", StringComparison.OrdinalIgnoreCase)) {
                        curName = v;
                    } else if (string.Equals(k, "Path", StringComparison.OrdinalIgnoreCase)) {
                        curPath = v;
                    } else if (string.Equals(k, "IsRelative", StringComparison.OrdinalIgnoreCase)) {
                        curRelative = !string.Equals(v, "0", StringComparison.Ordinal);
                    }
                }
                flushSection();
            } catch (Exception) {}
        }

        private static bool FirefoxProfileHasExtension(string profileDir) {
            try {
                string xpiFile = Path.Combine(profileDir, "extensions", FirefoxExtensionId + ".xpi");
                string xpiFolder = Path.Combine(profileDir, "extensions", FirefoxExtensionId);
                if (File.Exists(xpiFile) || Directory.Exists(xpiFolder)) {
                    return true;
                }

                string extJson = Path.Combine(profileDir, "extensions.json");
                if (File.Exists(extJson)) {
                    string raw = File.ReadAllText(extJson, Encoding.UTF8);
                    if (raw.IndexOf(FirefoxExtensionId, StringComparison.OrdinalIgnoreCase) < 0) {
                        return false;
                    }

                    Dictionary<string, object> parsed = DeserializeJsonObject(raw);
                    if (parsed != null) {
                        object addonsObj;
                        if (parsed.TryGetValue("addons", out addonsObj) && addonsObj is IEnumerable && !(addonsObj is string)) {
                            foreach (object item in (IEnumerable)addonsObj) {
                                var addon = item as Dictionary<string, object>;
                                if (addon == null) continue;
                                string id = ReadString(addon, "id", "");
                                if (string.Equals(id, FirefoxExtensionId, StringComparison.OrdinalIgnoreCase)) {
                                    bool userDisabled = ReadBool(addon, "userDisabled", false);
                                    bool appDisabled = ReadBool(addon, "appDisabled", false);
                                    return !userDisabled && !appDisabled;
                                }
                            }
                        }
                    }
                    return true;
                }
            } catch (Exception) {}
            return false;
        }

        private static void DiscoverChromiumProfiles(
            List<DiscoveredBrowserProfile> results,
            string family,
            string browserLabel,
            string userDataDir,
            string exePath,
            string unpackedExtDir
        ) {
            if (!Directory.Exists(userDataDir)) return;
            try {
                // Touch Local State safely if present (verifies valid Chromium User Data root)
                string localStatePath = Path.Combine(userDataDir, "Local State");
                if (File.Exists(localStatePath)) {
                    // Valid User Data folder
                }

                string normExtBackslash = (unpackedExtDir ?? "").TrimEnd('\\', '/');
                string normExtEscapedJson = normExtBackslash.Replace("\\", "\\\\");
                string normExtForward = normExtBackslash.Replace('\\', '/');

                string[] subDirs = Directory.GetDirectories(userDataDir);
                Array.Sort(subDirs, StringComparer.OrdinalIgnoreCase);

                for (int i = 0; i < subDirs.Length; i++) {
                    string subDir = subDirs[i];
                    string dirName = Path.GetFileName(subDir);
                    if (!string.Equals(dirName, "Default", StringComparison.Ordinal) &&
                        !dirName.StartsWith("Profile ", StringComparison.Ordinal)) {
                        continue;
                    }

                    if (ChromiumProfileHasExtension(subDir, normExtBackslash, normExtEscapedJson, normExtForward)) {
                        results.Add(new DiscoveredBrowserProfile {
                            ProfileKey = family + ":" + dirName,
                            BrowserFamily = family,
                            BrowserDisplayName = browserLabel,
                            ProfileDirOrName = dirName,
                            ExecutablePath = exePath
                        });
                    }
                }
            } catch (Exception) {}
        }

        private static bool ChromiumProfileHasExtension(
            string profileDir,
            string normExtBackslash,
            string normExtEscapedJson,
            string normExtForward
        ) {
            try {
                string installedDir = Path.Combine(profileDir, "Extensions", ChromiumExtensionId);
                if (Directory.Exists(installedDir)) {
                    string[] entries = Directory.GetFileSystemEntries(installedDir);
                    if (entries != null && entries.Length > 0) {
                        return true;
                    }
                }

                bool anyPrefParsed = false;
                bool explicitlyDisabled = false;
                string[] prefFiles = new[] { "Secure Preferences", "Preferences" };
                for (int i = 0; i < prefFiles.Length; i++) {
                    string fp = Path.Combine(profileDir, prefFiles[i]);
                    if (!File.Exists(fp)) continue;
                    try {
                        string raw = ReadAllTextShared(fp);
                        if (string.IsNullOrEmpty(raw)) continue;

                        Dictionary<string, object> root = DeserializeJsonObject(raw);
                        if (root != null) {
                            anyPrefParsed = true;
                        }

                        bool matchesId = raw.IndexOf(ChromiumExtensionId, StringComparison.OrdinalIgnoreCase) >= 0;
                        bool matchesPath = !string.IsNullOrEmpty(normExtBackslash) && (
                            raw.IndexOf(normExtEscapedJson, StringComparison.OrdinalIgnoreCase) >= 0 ||
                            raw.IndexOf(normExtForward, StringComparison.OrdinalIgnoreCase) >= 0 ||
                            raw.IndexOf(normExtBackslash, StringComparison.OrdinalIgnoreCase) >= 0);

                        if (!matchesId && !matchesPath) continue;

                        if (root != null) {
                            object extObj;
                            if (root.TryGetValue("extensions", out extObj)) {
                                var extDict = extObj as Dictionary<string, object>;
                                object settingsObj;
                                if (extDict != null && extDict.TryGetValue("settings", out settingsObj)) {
                                    var settingsDict = settingsObj as Dictionary<string, object>;
                                    if (settingsDict != null) {
                                        object itemObj;
                                        if (settingsDict.TryGetValue(ChromiumExtensionId, out itemObj)) {
                                            var itemDict = itemObj as Dictionary<string, object>;
                                            if (itemDict != null) {
                                                int state = ReadInt(itemDict, "state", 1);
                                                if (state == 0) {
                                                    explicitlyDisabled = true;
                                                    return false;
                                                }
                                                return true;
                                            }
                                            return true;
                                        }
                                    }
                                }
                            }

                            object protObj;
                            if (!explicitlyDisabled && root.TryGetValue("protection", out protObj)) {
                                var protDict = protObj as Dictionary<string, object>;
                                object macsObj;
                                if (protDict != null && protDict.TryGetValue("macs", out macsObj)) {
                                    var macsDict = macsObj as Dictionary<string, object>;
                                    object macExtObj;
                                    if (macsDict != null && macsDict.TryGetValue("extensions", out macExtObj)) {
                                        var macExtDict = macExtObj as Dictionary<string, object>;
                                        object macSettingsObj;
                                        if (macExtDict != null && macExtDict.TryGetValue("settings", out macSettingsObj)) {
                                            var macSettingsDict = macSettingsObj as Dictionary<string, object>;
                                            if (macSettingsDict != null && macSettingsDict.ContainsKey(ChromiumExtensionId)) {
                                                return true;
                                            }
                                        }
                                    }
                                }
                            }
                        }
                        if (!explicitlyDisabled) {
                            return true;
                        }
                    } catch (Exception) {}
                }

                // Fallback when running Edge locks or App-protects Preferences while Local Extension Settings exists
                if (!anyPrefParsed && !explicitlyDisabled) {
                    string localExtStorage = Path.Combine(profileDir, "Local Extension Settings", ChromiumExtensionId);
                    if (Directory.Exists(localExtStorage)) {
                        return true;
                    }
                }
            } catch (Exception) {}
            return false;
        }

        private static string ReadAllTextShared(string path) {
            using (var fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
            using (var sr = new StreamReader(fs, Encoding.UTF8, true)) {
                return sr.ReadToEnd();
            }
        }

        private static bool HasOpenBrowserWindow(string windowClass, string expectedProcessName) {
            var matchingPids = new HashSet<uint>();
            try {
                Process[] procs = Process.GetProcessesByName(expectedProcessName);
                for (int i = 0; i < procs.Length; i++) {
                    try { matchingPids.Add((uint)procs[i].Id); } catch (Exception) {}
                    finally { try { procs[i].Dispose(); } catch (Exception) {} }
                }
            } catch (Exception) {}

            if (matchingPids.Count == 0) {
                return false;
            }

            bool found = false;
            try {
                EnumWindows(delegate(IntPtr hWnd, IntPtr lParam) {
                    if (!IsWindowVisible(hWnd)) {
                        return true;
                    }
                    var sb = new StringBuilder(64);
                    if (GetClassName(hWnd, sb, sb.Capacity) > 0 &&
                        string.Equals(sb.ToString(), windowClass, StringComparison.Ordinal)) {
                        uint winPid;
                        GetWindowThreadProcessId(hWnd, out winPid);
                        if (matchingPids.Contains(winPid)) {
                            found = true;
                            return false;
                        }
                    }
                    return true;
                }, IntPtr.Zero);
            } catch (Exception) {}
            return found;
        }

        private static HashSet<IntPtr> SnapshotBrowserWindows(string windowClass) {
            var set = new HashSet<IntPtr>();
            try {
                EnumWindows(delegate(IntPtr hWnd, IntPtr lParam) {
                    var sb = new StringBuilder(64);
                    if (GetClassName(hWnd, sb, sb.Capacity) > 0 &&
                        string.Equals(sb.ToString(), windowClass, StringComparison.Ordinal)) {
                        set.Add(hWnd);
                    }
                    return true;
                }, IntPtr.Zero);
            } catch (Exception) {}
            return set;
        }

        private static async Task MinimizeNewBrowserWindowsAsync(HashSet<IntPtr> preExisting, string windowClass, string expectedProcessName) {
            try {
                DateTime deadline = DateTime.UtcNow.AddSeconds(14.0);
                DateTime firstSeenAt = DateTime.MinValue;
                while (DateTime.UtcNow < deadline) {
                    await Task.Delay(50).ConfigureAwait(false);
                    var matchingPids = new HashSet<uint>();
                    try {
                        Process[] procs = Process.GetProcessesByName(expectedProcessName);
                        for (int i = 0; i < procs.Length; i++) {
                            try { matchingPids.Add((uint)procs[i].Id); } catch (Exception) {}
                            finally { try { procs[i].Dispose(); } catch (Exception) {} }
                        }
                    } catch (Exception) {}

                    if (matchingPids.Count > 0) {
                        bool shouldMinimizeNow = firstSeenAt != DateTime.MinValue &&
                            (DateTime.UtcNow - firstSeenAt).TotalMilliseconds >= 3500;
                        bool sawTarget = false;

                        EnumWindows(delegate(IntPtr hWnd, IntPtr lParam) {
                            if (preExisting.Contains(hWnd) || !IsWindowVisible(hWnd)) {
                                return true;
                            }
                            var sb = new StringBuilder(64);
                            if (GetClassName(hWnd, sb, sb.Capacity) > 0 &&
                                string.Equals(sb.ToString(), windowClass, StringComparison.Ordinal)) {
                                uint winPid;
                                GetWindowThreadProcessId(hWnd, out winPid);
                                if (!matchingPids.Contains(winPid)) {
                                    return true;
                                }
                                sawTarget = true;
                                if (shouldMinimizeNow && !IsIconic(hWnd)) {
                                    ShowWindowAsync(hWnd, SwMinimize);
                                }
                            }
                            return true;
                        }, IntPtr.Zero);

                        if (sawTarget && firstSeenAt == DateTime.MinValue) {
                            firstSeenAt = DateTime.UtcNow;
                            DateTime minHoldDeadline = firstSeenAt.AddSeconds(5.5);
                            if (minHoldDeadline > deadline) {
                                deadline = minHoldDeadline;
                            }
                        }
                    }

                    if (firstSeenAt != DateTime.MinValue &&
                        (DateTime.UtcNow - firstSeenAt).TotalMilliseconds >= 4500) {
                        break;
                    }
                }
            } catch (Exception) {}
        }

        public static string FindBrowserExecutable(string browserFamily) {
            string family = (browserFamily ?? "").Trim().ToLowerInvariant();
            string regExeName;
            List<string> candidates = new List<string>();

            string pf = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles);
            string pfx86 = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86);
            string local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);

            if (family == "edge") {
                regExeName = "msedge.exe";
                if (!string.IsNullOrEmpty(pfx86)) candidates.Add(Path.Combine(pfx86, @"Microsoft\Edge\Application\msedge.exe"));
                if (!string.IsNullOrEmpty(pf)) candidates.Add(Path.Combine(pf, @"Microsoft\Edge\Application\msedge.exe"));
                if (!string.IsNullOrEmpty(local)) candidates.Add(Path.Combine(local, @"Microsoft\Edge\Application\msedge.exe"));
            } else if (family == "firefox") {
                regExeName = "firefox.exe";
                if (!string.IsNullOrEmpty(pf)) {
                    candidates.Add(Path.Combine(pf, @"Firefox Developer Edition\firefox.exe"));
                    candidates.Add(Path.Combine(pf, @"Firefox Nightly\firefox.exe"));
                    candidates.Add(Path.Combine(pf, @"Mozilla Firefox\firefox.exe"));
                }
                if (!string.IsNullOrEmpty(pfx86)) {
                    candidates.Add(Path.Combine(pfx86, @"Firefox Developer Edition\firefox.exe"));
                    candidates.Add(Path.Combine(pfx86, @"Mozilla Firefox\firefox.exe"));
                }
                if (!string.IsNullOrEmpty(local)) {
                    candidates.Add(Path.Combine(local, @"Firefox Developer Edition\firefox.exe"));
                    candidates.Add(Path.Combine(local, @"Mozilla Firefox\firefox.exe"));
                }
            } else {
                regExeName = "chrome.exe";
                if (!string.IsNullOrEmpty(pf)) candidates.Add(Path.Combine(pf, @"Google\Chrome\Application\chrome.exe"));
                if (!string.IsNullOrEmpty(pfx86)) candidates.Add(Path.Combine(pfx86, @"Google\Chrome\Application\chrome.exe"));
                if (!string.IsNullOrEmpty(local)) candidates.Add(Path.Combine(local, @"Google\Chrome\Application\chrome.exe"));
            }

            // Check App Paths in HKCU and HKLM
            string subKey = @"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\" + regExeName;
            foreach (RegistryKey hive in new[] { Registry.CurrentUser, Registry.LocalMachine }) {
                try {
                    using (RegistryKey k = hive.OpenSubKey(subKey, false)) {
                        if (k != null) {
                            string val = k.GetValue(null) as string;
                            if (!string.IsNullOrWhiteSpace(val)) {
                                string cleaned = val.Trim().Trim('"');
                                if (File.Exists(cleaned)) return cleaned;
                            }
                        }
                    }
                } catch (Exception) {}
            }

            for (int i = 0; i < candidates.Count; i++) {
                if (!string.IsNullOrEmpty(candidates[i]) && File.Exists(candidates[i])) {
                    return candidates[i];
                }
            }
            return null;
        }

        public static void OpenChromiumExtensionInstallGuide(Form owner, string appRoot, string browserFamily) {
            bool isEdge = string.Equals(browserFamily, "edge", StringComparison.OrdinalIgnoreCase);
            string browserLabel = isEdge ? "Microsoft Edge" : "Google Chrome";
            string extUrl = isEdge ? "edge://extensions" : "chrome://extensions";
            string extDir = Path.Combine(appRoot, "extension");

            bool copied = TryCopyClipboard(extDir);

            try {
                if (Directory.Exists(extDir)) {
                    using (Process.Start(new ProcessStartInfo("explorer.exe", "\"" + extDir + "\"") { UseShellExecute = true })) {}
                }
            } catch (Exception) {}

            string browserExe = FindBrowserExecutable(isEdge ? "edge" : "chrome");
            bool openedBrowser = false;
            if (!string.IsNullOrEmpty(browserExe)) {
                try {
                    using (Process.Start(new ProcessStartInfo(browserExe, extUrl) { UseShellExecute = false })) {}
                    openedBrowser = true;
                } catch (Exception) {}
            }

            var msg = new StringBuilder();
            msg.AppendLine("已为您打开本地扩展目录" + (copied ? "，并将扩展路径自动复制到剪贴板：" : "："));
            msg.AppendLine(extDir);
            msg.AppendLine();
            if (!openedBrowser) {
                msg.AppendLine("（未在默认路径检测到 " + browserLabel + "，请手动打开浏览器并访问 " + extUrl + "）");
                msg.AppendLine();
            }
            msg.AppendLine("仅需 3 步（约 5 秒）完成一次性安装：");
            msg.AppendLine("  1. 在 " + browserLabel + " 扩展页（" + extUrl + "）开启【开发人员模式】");
            msg.AppendLine("  2. 点击【加载解压缩的扩展】按钮");
            msg.AppendLine("  3. 在文件夹地址栏按 Ctrl + V 粘贴路径 → 回车 → 点击【选择文件夹】");

            MessageBox.Show(
                owner,
                msg.ToString(),
                "安装 " + browserLabel + " 保活扩展",
                MessageBoxButtons.OK,
                MessageBoxIcon.Information);
        }

        public static void OpenFirefoxExtensionInstallGuide(Form owner, string appRoot) {
            string ffDir = Path.Combine(appRoot, "extension-firefox");
            string xpiPath = Path.Combine(ffDir, "aistudio-pg-cookie-sync.xpi");
            string manifestPath = Path.Combine(ffDir, "manifest.json");

            string targetPath = File.Exists(xpiPath)
                ? xpiPath
                : (File.Exists(manifestPath) ? manifestPath : ffDir);

            bool copied = TryCopyClipboard(targetPath);

            try {
                if (File.Exists(targetPath)) {
                    using (Process.Start(new ProcessStartInfo("explorer.exe", "/select,\"" + targetPath + "\"") { UseShellExecute = true })) {}
                } else if (Directory.Exists(ffDir)) {
                    using (Process.Start(new ProcessStartInfo("explorer.exe", "\"" + ffDir + "\"") { UseShellExecute = true })) {}
                }
            } catch (Exception) {}

            var msg = new StringBuilder();
            msg.AppendLine("已在资源管理器中定位扩展文件" + (copied ? "，并将路径复制到剪贴板：" : "："));
            msg.AppendLine(targetPath);
            msg.AppendLine();
            msg.AppendLine("【方式一：Firefox Developer Edition / Nightly / ESR 永久安装（推荐）】");
            msg.AppendLine("  1. 在火狐地址栏打开 about:config，将 xpinstall.signatures.required 设为 false");
            msg.AppendLine("  2. 打开 about:addons，将已选中的 aistudio-pg-cookie-sync.xpi 直接拖入页面即可永久安装");
            msg.AppendLine();
            msg.AppendLine("【方式二：Firefox Release 标准版加载】");
            msg.AppendLine("  1. 在火狐地址栏打开 about:debugging#/runtime/this-firefox");
            msg.AppendLine("  2. 点击【临时载入附加组件…】");
            msg.AppendLine("  3. 在文件框按 Ctrl + V 粘贴路径（选择 .xpi 或 manifest.json）并确认");

            MessageBox.Show(
                owner,
                msg.ToString(),
                "安装 Mozilla Firefox 保活扩展",
                MessageBoxButtons.OK,
                MessageBoxIcon.Information);
        }

        public static bool OpenUrlInDefaultBrowser(string url) {
            if (string.IsNullOrWhiteSpace(url)) return false;
            Uri parsed;
            if (!Uri.TryCreate(url.Trim(), UriKind.Absolute, out parsed)) return false;
            if (!string.Equals(parsed.Scheme, Uri.UriSchemeHttp, StringComparison.OrdinalIgnoreCase) &&
                !string.Equals(parsed.Scheme, Uri.UriSchemeHttps, StringComparison.OrdinalIgnoreCase)) {
                return false;
            }
            try {
                using (Process.Start(new ProcessStartInfo(parsed.AbsoluteUri) { UseShellExecute = true })) {}
                return true;
            } catch (Exception) {
                return false;
            }
        }

        private static bool TryCopyClipboard(string text) {
            if (string.IsNullOrEmpty(text)) return false;
            try {
                Clipboard.SetText(text);
                return true;
            } catch (ExternalException) {
                return false;
            } catch (Exception) {
                return false;
            }
        }

        private static bool IsSafeProfileArgument(string token) {
            if (string.IsNullOrWhiteSpace(token) || token.Length > 128) return false;
            if (token.StartsWith("-", StringComparison.Ordinal) || token.IndexOf("..", StringComparison.Ordinal) >= 0) {
                return false;
            }
            char[] forbidden = new[] { '\r', '\n', '\0', '"', ';', '|', '&', '`', '<', '>', '*', '?', '/', '\\', ':' };
            return token.IndexOfAny(forbidden) < 0;
        }

        private static JavaScriptSerializer CreateSerializer() {
            return new JavaScriptSerializer { MaxJsonLength = int.MaxValue };
        }

        private static Dictionary<string, object> TryReadJsonObject(string path) {
            try {
                if (!File.Exists(path)) return null;
                string raw = File.ReadAllText(path, Encoding.UTF8);
                return DeserializeJsonObject(raw);
            } catch (Exception) {
                return null;
            }
        }

        private static Dictionary<string, object> DeserializeJsonObject(string raw) {
            if (string.IsNullOrWhiteSpace(raw)) return null;
            try {
                return CreateSerializer().Deserialize<Dictionary<string, object>>(raw);
            } catch (Exception) {
                return null;
            }
        }

        private static int CountListItems(Dictionary<string, object> dict, string key) {
            object val;
            if (dict == null || !dict.TryGetValue(key, out val) || val == null || val is string) return 0;
            var col = val as ICollection;
            if (col != null) return col.Count;
            var en = val as IEnumerable;
            if (en == null) return 0;
            int count = 0;
            foreach (object _ in en) count++;
            return count;
        }

        private static string ReadString(Dictionary<string, object> dict, string key, string fallback) {
            object val;
            if (dict != null && dict.TryGetValue(key, out val) && val != null) {
                return Convert.ToString(val, CultureInfo.InvariantCulture) ?? fallback;
            }
            return fallback;
        }

        private static bool ReadBool(Dictionary<string, object> dict, string key, bool fallback) {
            object val;
            if (dict != null && dict.TryGetValue(key, out val) && val != null) {
                try { return Convert.ToBoolean(val, CultureInfo.InvariantCulture); } catch (Exception) {}
            }
            return fallback;
        }

        private static int ReadInt(Dictionary<string, object> dict, string key, int fallback) {
            object val;
            if (dict != null && dict.TryGetValue(key, out val) && val != null) {
                try { return Convert.ToInt32(val, CultureInfo.InvariantCulture); } catch (Exception) {}
            }
            return fallback;
        }
    }
}
