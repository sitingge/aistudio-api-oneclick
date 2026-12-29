package aistudio

import (
	"context"
	"crypto/tls"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/Mag1cFall/AIStudio2API/internal/camoufoxnative"
	"github.com/Mag1cFall/fhttp/http2"
)

func newTestClientNoRedirect(srv *httptest.Server) *http.Client {
	client := srv.Client()
	client.CheckRedirect = func(_ *http.Request, _ []*http.Request) error {
		return http.ErrUseLastResponse
	}
	return client
}

func TestLoadPageDiagnostics(t *testing.T) {
	t.Run("servicerestricted redirect", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			http.Redirect(w, r, "https://myaccount.google.com/restrictions/200?hl=en", http.StatusFound)
		}))
		defer srv.Close()

		rt := &goWAARuntime{client: newTestClientNoRedirect(srv), pageURL: srv.URL + "/prompts/new_chat"}
		_, err := rt.loadPage(context.Background())
		if err == nil || !strings.Contains(err.Error(), "servicerestricted") {
			t.Fatalf("expected servicerestricted error, got %v", err)
		}
	})

	t.Run("available regions redirect", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			http.Redirect(w, r, "https://aistudio.google.com/docs/available-regions", http.StatusFound)
		}))
		defer srv.Close()

		rt := &goWAARuntime{client: newTestClientNoRedirect(srv), pageURL: srv.URL + "/prompts/new_chat"}
		_, err := rt.loadPage(context.Background())
		if !errors.Is(err, camoufoxnative.ErrRegionNotSupported) {
			t.Fatalf("expected ErrRegionNotSupported, got %v", err)
		}
	})

	t.Run("missing WIu0Nc includes title", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("<html><head><title>Account Restricted</title></head><body>no key</body></html>"))
		}))
		defer srv.Close()

		rt := &goWAARuntime{client: srv.Client(), pageURL: srv.URL + "/prompts/new_chat"}
		_, err := rt.loadPage(context.Background())
		if err == nil || !strings.Contains(err.Error(), "Account Restricted") {
			t.Fatalf("expected title in error, got %v", err)
		}
	})
}

func TestBrowserRoundTripperConcurrentHTTP2Streams(t *testing.T) {
	req1Entered := make(chan struct{})
	releaseReq1 := make(chan struct{})
	var req1Once sync.Once

	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/slow" {
			req1Once.Do(func() { close(req1Entered) })
			select {
			case <-releaseReq1:
			case <-r.Context().Done():
				return
			}
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("slow-ok"))
			return
		}
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("fast-ok"))
	}))
	srv.EnableHTTP2 = true
	srv.StartTLS()
	defer srv.Close()

	pool := &firefoxConnPool{
		dial: func(ctx context.Context, address string, _ bool, _ *connectionTiming) (net.Conn, error) {
			d := &tls.Dialer{
				Config: &tls.Config{
					InsecureSkipVerify: true,
					NextProtos:         []string{http2.NextProtoTLS},
				},
			}
			return d.DialContext(ctx, "tcp", address)
		},
		conns:       map[string][]*http2.ClientConn{},
		experienced: map[*http2.ClientConn]bool{},
		dialing:     map[string]int{},
		added:       make(chan struct{}),
	}
	pool.transport = &http2.Transport{
		ConnPool:                   pool,
		ConnectionFlow:             firefoxConnectionWindowUpdate,
		IdleConnTimeout:            browserIdleConnTimeout,
		InitialStreamID:            firefoxInitialStreamID,
		PingTimeout:                firefoxPingTimeout,
		PseudoHeaderOrder:          firefoxPseudoHeaderOrder,
		PushHandler:                &http2.DefaultPushHandler{},
		ReadIdleTimeout:            firefoxPingThreshold,
		Settings:                   firefoxHTTP2Settings,
		SettingsOrder:              firefoxHTTP2SettingsOrder,
		StrictMaxConcurrentStreams: true,
		StreamWindowUpdate:         firefoxStreamWindowUpdate,
		WindowUpdateThreshold:      firefoxWindowUpdateThreshold,
	}
	rt := &browserRoundTripper{
		preflights: map[string]preflightGrant{},
		transport:  pool.transport,
		pool:       pool,
	}
	defer rt.CloseIdleConnections()

	client := &http.Client{Transport: rt}
	req1Err := make(chan error, 1)
	go func() {
		resp, err := client.Post(srv.URL+"/slow", "application/json", strings.NewReader(`["slow"]`))
		if err != nil {
			req1Err <- err
			return
		}
		body, readErr := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if readErr != nil {
			req1Err <- readErr
			return
		}
		if string(body) != "slow-ok" {
			req1Err <- errors.New("unexpected slow body: " + string(body))
			return
		}
		req1Err <- nil
	}()

	select {
	case <-req1Entered:
	case <-time.After(3 * time.Second):
		t.Fatal("slow H2 request never reached test server")
	}

	// While slow request #1 is still blocked before response headers, fast request #2 must succeed concurrently!
	fastDone := make(chan error, 1)
	go func() {
		resp, err := client.Post(srv.URL+"/fast", "application/json", strings.NewReader(`["fast"]`))
		if err != nil {
			fastDone <- err
			return
		}
		body, readErr := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if readErr != nil {
			fastDone <- readErr
			return
		}
		if string(body) != "fast-ok" {
			fastDone <- errors.New("unexpected fast body: " + string(body))
			return
		}
		fastDone <- nil
	}()

	select {
	case err := <-fastDone:
		if err != nil {
			t.Fatalf("concurrent fast H2 request failed: %v", err)
		}
	case <-time.After(3 * time.Second):
		close(releaseReq1)
		t.Fatal("fast H2 request blocked waiting for slow H2 request on browserRoundTripper!")
	}

	close(releaseReq1)
	select {
	case err := <-req1Err:
		if err != nil {
			t.Fatalf("slow H2 request failed: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("slow H2 request did not finish after release")
	}
}
