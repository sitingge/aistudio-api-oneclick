package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	_ "time/tzdata"

	"github.com/Mag1cFall/AIStudio2API/internal/aistudio"
)

const (
	defaultModel       = "gemini-3.7-flash"
	generateContentURL = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/GenerateContent"
	engineName         = "spidermonkey-159"
	maxUnaryBodyBytes  = 128 << 20
	streamReadBufBytes = 32 * 1024
)

func normalizeProxySetting(raw string) string {
	val := strings.TrimSpace(raw)
	switch strings.ToLower(val) {
	case "", "direct", "none", "off", "false", "0":
		return ""
	default:
		return val
	}
}

func redactProxyURL(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return ""
	}
	parsed, err := url.Parse(trimmed)
	if err != nil {
		if strings.Contains(trimmed, "@") {
			return "[redacted-proxy]"
		}
		return trimmed
	}
	return parsed.Redacted()
}

func probeHTTPConnectProxy(ctx context.Context, proxyAddr, target string) bool {
	dialer := &net.Dialer{Timeout: 150 * time.Millisecond}
	conn, err := dialer.DialContext(ctx, "tcp", proxyAddr)
	if err != nil {
		return false
	}
	defer conn.Close()
	deadline := time.Now().Add(300 * time.Millisecond)
	if ctxDeadline, ok := ctx.Deadline(); ok && ctxDeadline.Before(deadline) {
		deadline = ctxDeadline
	}
	_ = conn.SetDeadline(deadline)
	req := &http.Request{
		Method: http.MethodConnect,
		URL:    &url.URL{Host: target},
		Host:   target,
		Header: make(http.Header),
	}
	if err := req.Write(conn); err != nil {
		return false
	}
	resp, err := http.ReadResponse(bufio.NewReader(io.LimitReader(conn, 4096)), req)
	if err != nil {
		return false
	}
	_ = resp.Body.Close()
	return resp.StatusCode == http.StatusOK
}

func discoverProxy() string {
	if raw, ok := os.LookupEnv("AISTUDIO_PROXY"); ok {
		trimmed := strings.TrimSpace(raw)
		if trimmed != "" {
			// AISTUDIO_PROXY=direct/none/off 显式要求直连，不得再回落到 HTTPS_PROXY 或本地端口扫描
			return normalizeProxySetting(trimmed)
		}
	}
	for _, envName := range []string{"HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"} {
		if raw := strings.TrimSpace(os.Getenv(envName)); raw != "" {
			if norm := normalizeProxySetting(raw); norm != "" {
				return norm
			}
		}
	}
	probeCtx, cancel := context.WithTimeout(context.Background(), 1500*time.Millisecond)
	defer cancel()
	for _, port := range []int{7890, 7897, 10808, 10809, 2080} {
		addr := fmt.Sprintf("127.0.0.1:%d", port)
		if probeHTTPConnectProxy(probeCtx, addr, "aistudio.google.com:443") {
			return "http://" + addr
		}
	}
	return ""
}

func main() {
	aistudio.EnsureFallbackDNS()
	slog.SetDefault(slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{Level: slog.LevelInfo})))

	defaultStateDir := os.Getenv("WAA_STATE_DIR")
	if defaultStateDir == "" {
		defaultStateDir = filepath.Join(os.TempDir(), "aistudio_waa_workers")
	}
	defaultLocale := os.Getenv("WAA_LOCALE")
	if defaultLocale == "" {
		defaultLocale = "en-US"
	}
	defaultTZ := os.Getenv("AISTUDIO_TIMEZONE")
	if defaultTZ == "" {
		defaultTZ = "America/Los_Angeles"
	}

	checkMode := flag.Bool("check", false, "Verify runtime binary and exit")
	proxyURL := flag.String("proxy", "", "Upstream HTTP/HTTPS/SOCKS5 proxy URL")
	stateDir := flag.String("state-dir", defaultStateDir, "Directory for worker fingerprints and interpreter cache")
	locale := flag.String("locale", defaultLocale, "Browser profile locale")
	timezone := flag.String("timezone", defaultTZ, "Browser profile IANA timezone")
	flag.Parse()

	if *checkMode {
		_ = json.NewEncoder(os.Stdout).Encode(map[string]any{
			"ok":     true,
			"engine": engineName,
			"mode":   "ipc",
		})
		return
	}

	proxyFlagSet := false
	flag.Visit(func(f *flag.Flag) {
		if f.Name == "proxy" {
			proxyFlagSet = true
		}
	})
	var effectiveProxy string
	if proxyFlagSet {
		// 显式传入 -proxy（包括 -proxy "" 或 -proxy direct）时以其为准，空值即直连
		effectiveProxy = normalizeProxySetting(*proxyURL)
	} else {
		effectiveProxy = discoverProxy()
	}

	pool := NewWorkerPool(*stateDir, effectiveProxy, *locale, *timezone)
	defer pool.CloseAll()

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	slog.Info("WAA Signer IPC 服务已启动 (SpiderMonkey 159 内核)", "proxy", redactProxyURL(effectiveProxy), "state_dir", *stateDir)
	if err := serveIPC(ctx, os.Stdin, os.Stdout, pool); err != nil && !errors.Is(err, context.Canceled) {
		slog.Error("IPC 服务异常退出", "error", err)
		os.Exit(1)
	}
}
