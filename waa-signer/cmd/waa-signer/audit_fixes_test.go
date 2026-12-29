package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/Mag1cFall/AIStudio2API/internal/aistudio"
	"github.com/Mag1cFall/AIStudio2API/internal/camoufoxnative"
)

type auditMockWorker struct {
	*fakePoolWorker
	onMint func(context.Context, string, string) (string, http.Header, error)
}

func (w *auditMockWorker) ProofByDigest(ctx context.Context, digest, page string) (string, http.Header, error) {
	if w.onMint != nil {
		return w.onMint(ctx, digest, page)
	}
	return w.fakePoolWorker.ProofByDigest(ctx, digest, page)
}

func TestWorkerPoolInUsePreventsEvictionAndCloseAllBlocksOrphans(t *testing.T) {
	pool, factory := newOfflinePool()

	// 1. Leased worker with backdated createdAt MUST NOT be evicted while inUse > 0
	lease, err := pool.AcquireWorker(context.Background(), offlineCookies, 0, defaultModel, "")
	if err != nil {
		t.Fatalf("acquire failed: %v", err)
	}
	key := lease.key
	lease.entry.createdAt = time.Now().Add(-maxWorkerAge - time.Hour)
	lease.entry.lastUsed = lease.entry.createdAt

	pool.evictExpiredEntries("")
	pool.mu.RLock()
	_, stillPresent := pool.entries[key]
	inUse := lease.entry.inUse
	pool.mu.RUnlock()
	if !stillPresent || inUse != 1 {
		t.Fatalf("in-use entry must not be evicted: present=%v inUse=%d", stillPresent, inUse)
	}

	lease.Release()

	// After Release, inUse drops to 0 and eviction succeeds
	pool.evictExpiredEntries("")
	pool.mu.RLock()
	_, presentAfterRelease := pool.entries[key]
	pool.mu.RUnlock()
	if presentAfterRelease {
		t.Fatal("expected expired entry to be evicted after Release")
	}

	// 2. Concurrent AcquireWorker blocked behind entry.mu when CloseAll runs must NOT create an orphan worker
	lease2, err := pool.AcquireWorker(context.Background(), offlineCookies, 1, defaultModel, "")
	if err != nil {
		t.Fatalf("acquire 2 failed: %v", err)
	}
	callsBefore := factory.calls()

	acquireErrCh := make(chan error, 1)
	go func() {
		l, acquireErr := pool.AcquireWorker(context.Background(), offlineCookies, 1, defaultModel, "")
		if l != nil {
			l.Release()
		}
		acquireErrCh <- acquireErr
	}()
	time.Sleep(30 * time.Millisecond)

	closeDone := make(chan struct{})
	go func() {
		pool.CloseAll()
		close(closeDone)
	}()
	time.Sleep(30 * time.Millisecond)
	lease2.Release()

	select {
	case <-closeDone:
	case <-time.After(3 * time.Second):
		t.Fatal("CloseAll timed out")
	}
	select {
	case acquireErr := <-acquireErrCh:
		if !errors.Is(acquireErr, errWorkerPoolClosed) {
			t.Fatalf("expected errWorkerPoolClosed, got %v", acquireErr)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("blocked AcquireWorker did not return after CloseAll")
	}
	if factory.calls() != callsBefore {
		t.Fatalf("CloseAll race created orphan worker: calls before=%d after=%d", callsBefore, factory.calls())
	}
}

func TestServeIPCExitsImmediatelyOnContextCancel(t *testing.T) {
	pool, _ := newOfflinePool()
	inR, inW := io.Pipe()
	defer inW.Close() // intentionally left open until test cleanup to simulate open stdin on SIGTERM
	outR, outW := io.Pipe()

	ctx, cancel := context.WithCancel(context.Background())
	errCh := make(chan error, 1)
	go func() {
		errCh <- serveIPC(ctx, inR, outW, pool)
		_ = outW.Close()
	}()

	dec := json.NewDecoder(outR)
	var ready ipcResponse
	if err := dec.Decode(&ready); err != nil || ready.Event != "ready" {
		t.Fatalf("unexpected ready banner: %+v err=%v", ready, err)
	}

	// Spin up one worker via proof.mint
	raw, _ := json.Marshal(map[string]any{
		"id":     1,
		"method": "proof.mint",
		"params": map[string]any{
			"cookies": offlineCookies,
			"prompt":  "hello",
		},
	})
	_, _ = inW.Write(append(raw, '\n'))
	var mintResp ipcResponse
	if err := dec.Decode(&mintResp); err != nil || !mintResp.OK {
		t.Fatalf("mint failed: %+v err=%v", mintResp, err)
	}
	if pool.ActiveCount() != 1 {
		t.Fatalf("expected 1 active worker, got %d", pool.ActiveCount())
	}

	// Cancel context while stdin is STILL open -> serveIPC must exit immediately and close all workers
	cancel()
	select {
	case err := <-errCh:
		if err != nil && !errors.Is(err, context.Canceled) {
			t.Fatalf("unexpected serveIPC exit error: %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("serveIPC blocked on stdin instead of exiting on context cancel")
	}
	if pool.ActiveCount() != 0 {
		t.Fatalf("expected pool.CloseAll on context cancel, active=%d", pool.ActiveCount())
	}
}

func TestServeIPCRecoversFromHandlerPanic(t *testing.T) {
	pool, _ := newOfflinePool()
	pool.factory = func(context.Context, string, camoufoxnative.Options, aistudio.StorageState) (poolWorker, error) {
		w := &fakePoolWorker{phase: aistudio.WorkerReady}
		w.onSend = func(context.Context, aistudio.ProtectedRequest) (*aistudio.RPCResponse, error) {
			panic("synthetic handler panic")
		}
		return w, nil
	}

	inR, inW := io.Pipe()
	outR, outW := io.Pipe()
	errCh := make(chan error, 1)
	go func() {
		errCh <- serveIPC(context.Background(), inR, outW, pool)
		_ = outW.Close()
	}()

	dec := json.NewDecoder(outR)
	var ready ipcResponse
	if err := dec.Decode(&ready); err != nil || ready.Event != "ready" {
		t.Fatalf("unexpected ready: %+v err=%v", ready, err)
	}

	writeReq := func(payload map[string]any) {
		raw, _ := json.Marshal(payload)
		_, _ = inW.Write(append(raw, '\n'))
	}

	writeReq(map[string]any{
		"id":     50,
		"method": "rpc.send",
		"params": map[string]any{
			"cookies": offlineCookies,
			"url":     generateContentURL,
			"body":    `["models/gemini",[],null,"!p"]`,
			"proof":   "!p",
			"stream":  true,
		},
	})
	var panicResp ipcResponse
	if err := dec.Decode(&panicResp); err != nil {
		t.Fatalf("decode panic response failed: %v", err)
	}
	if panicResp.ID != 50 || panicResp.OK || panicResp.Event != "error" || !strings.Contains(panicResp.Error, "internal signer panic") {
		t.Fatalf("unexpected panic error frame: %+v", panicResp)
	}

	// Process must remain alive and serve subsequent health check
	writeReq(map[string]any{"id": 51, "method": "health"})
	var healthResp ipcResponse
	if err := dec.Decode(&healthResp); err != nil || healthResp.ID != 51 || !healthResp.OK {
		t.Fatalf("IPC server did not survive panic: %+v err=%v", healthResp, err)
	}

	_ = inW.Close()
	<-errCh
}

func TestServeIPCCancelProofMintAndBoundedQueue(t *testing.T) {
	origQueued := maxIPCQueued
	maxIPCQueued = 2
	defer func() { maxIPCQueued = origQueued }()

	pool, _ := newOfflinePool()
	mintEntered := make(chan struct{})
	var mintOnce sync.Once
	releaseSends := make(chan struct{})

	pool.factory = func(_ context.Context, _ string, _ camoufoxnative.Options, state aistudio.StorageState) (poolWorker, error) {
		base := &fakePoolWorker{storage: cloneOfflineState(state), phase: aistudio.WorkerReady}
		base.onSend = func(ctx context.Context, req aistudio.ProtectedRequest) (*aistudio.RPCResponse, error) {
			select {
			case <-ctx.Done():
				return nil, ctx.Err()
			case <-releaseSends:
				return &aistudio.RPCResponse{
					StatusCode: 200,
					Header:     http.Header{"Content-Type": {"text/plain"}},
					Body:       io.NopCloser(strings.NewReader("ok")),
					Proof:      req.Proof,
				}, nil
			}
		}
		return &auditMockWorker{
			fakePoolWorker: base,
			onMint: func(ctx context.Context, _, _ string) (string, http.Header, error) {
				mintOnce.Do(func() { close(mintEntered) })
				<-ctx.Done()
				return "", nil, ctx.Err()
			},
		}, nil
	}

	inR, inW := io.Pipe()
	outR, outW := io.Pipe()
	errCh := make(chan error, 1)
	go func() {
		errCh <- serveIPC(context.Background(), inR, outW, pool)
		_ = outW.Close()
	}()

	respCh := make(chan ipcResponse, 512)
	go func() {
		defer close(respCh)
		dec := json.NewDecoder(outR)
		for {
			var r ipcResponse
			if err := dec.Decode(&r); err != nil {
				return
			}
			respCh <- r
		}
	}()

	if r := <-respCh; r.Event != "ready" {
		t.Fatalf("unexpected ready: %+v", r)
	}

	writeReq := func(payload map[string]any) {
		raw, _ := json.Marshal(payload)
		_, _ = inW.Write(append(raw, '\n'))
	}

	// 1. Verify proof.mint is cancellable via rpc.cancel
	writeReq(map[string]any{
		"id":     200,
		"method": "proof.mint",
		"params": map[string]any{
			"cookies": offlineCookies,
			"prompt":  "cancel-me",
		},
	})
	select {
	case <-mintEntered:
	case <-time.After(3 * time.Second):
		t.Fatal("proof.mint did not start")
	}
	writeReq(map[string]any{"id": 201, "method": "rpc.cancel", "params": map[string]any{"targetId": 200}})

	gotCancelOK := false
	gotMintCancelled := false
	deadline := time.After(3 * time.Second)
	for !(gotCancelOK && gotMintCancelled) {
		select {
		case r := <-respCh:
			if r.ID == 201 && r.OK {
				gotCancelOK = true
			}
			if r.ID == 200 && !r.OK {
				gotMintCancelled = true
			}
		case <-deadline:
			t.Fatalf("proof.mint cancellation timed out: cancelOK=%v mintCancelled=%v", gotCancelOK, gotMintCancelled)
		}
	}

	// 2. Verify bounded queue rejects overflow without blocking control plane
	// Fill 64 active slots + 2 queued slots = 66, then send 67th request -> must be rejected immediately
	for i := 1; i <= maxIPCConcurrent+2; i++ {
		writeReq(map[string]any{
			"id":     uint64(300 + i),
			"method": "rpc.send",
			"params": map[string]any{
				"cookies": offlineCookies,
				"url":     generateContentURL,
				"body":    `["models/gemini",[],null,"!p"]`,
				"proof":   "!p",
				"stream":  true,
			},
		})
	}
	writeReq(map[string]any{
		"id":     900,
		"method": "rpc.send",
		"params": map[string]any{
			"cookies": offlineCookies,
			"url":     generateContentURL,
			"body":    `["models/gemini",[],null,"!p"]`,
			"proof":   "!p",
			"stream":  true,
		},
	})

	overloadSeen := false
	deadline2 := time.After(3 * time.Second)
	for !overloadSeen {
		select {
		case r := <-respCh:
			if r.ID == 900 && !r.OK && r.Event == "error" && strings.Contains(r.Error, "overloaded") {
				overloadSeen = true
			}
		case <-deadline2:
			t.Fatal("expected overloaded error for request exceeding bounded IPC queue")
		}
	}

	close(releaseSends)
	writeReq(map[string]any{"id": 999, "method": "shutdown"})
	_ = inW.Close()
	select {
	case <-errCh:
	case <-time.After(3 * time.Second):
		t.Fatal("serveIPC did not shut down cleanly")
	}
}

func TestServeIPCRejectsNonGoogleRPCURLAndNoAuthInjection(t *testing.T) {
	pool, _ := newOfflinePool()
	var sendCalls atomic.Int32
	pool.factory = func(_ context.Context, _ string, _ camoufoxnative.Options, state aistudio.StorageState) (poolWorker, error) {
		w := &fakePoolWorker{storage: cloneOfflineState(state), phase: aistudio.WorkerReady}
		w.onSend = func(context.Context, aistudio.ProtectedRequest) (*aistudio.RPCResponse, error) {
			sendCalls.Add(1)
			return nil, errors.New("should never be called")
		}
		return w, nil
	}

	inR, inW := io.Pipe()
	outR, outW := io.Pipe()
	errCh := make(chan error, 1)
	go func() {
		errCh <- serveIPC(context.Background(), inR, outW, pool)
		_ = outW.Close()
	}()

	dec := json.NewDecoder(outR)
	var ready ipcResponse
	if err := dec.Decode(&ready); err != nil || ready.Event != "ready" {
		t.Fatalf("unexpected ready: %+v err=%v", ready, err)
	}

	for i, badURL := range []string{
		"https://evil.example.com/steal",
		"http://alkalimakersuite-pa.clients6.google.com/$rpc/test",
	} {
		raw, _ := json.Marshal(map[string]any{
			"id":     uint64(10 + i),
			"method": "rpc.send",
			"params": map[string]any{
				"cookies": offlineCookies,
				"url":     badURL,
				"body":    `["models/gemini",[],null,"!p"]`,
				"proof":   "!p",
				"stream":  false,
			},
		})
		_, _ = inW.Write(append(raw, '\n'))
		var resp ipcResponse
		if err := dec.Decode(&resp); err != nil {
			t.Fatalf("decode failed: %v", err)
		}
		if resp.OK || !strings.Contains(resp.Error, "allowed HTTPS Google") {
			t.Fatalf("expected non-Google URL %q to be rejected, got %+v", badURL, resp)
		}
	}
	if sendCalls.Load() != 0 {
		t.Fatalf("SendProtected should not be called for disallowed URLs, got %d calls", sendCalls.Load())
	}

	// Verify mergeSendHeaders never injects Authorization for disallowed URL
	w := &fakePoolWorker{storage: offlineState(t, offlineCookies), phase: aistudio.WorkerReady}
	hdrs := mergeSendHeaders(context.Background(), w, "https://evil.example.com/", nil, nil, "TIER1")
	if hdrs.Get("Authorization") != "" {
		t.Fatalf("Authorization leaked to non-Google URL: %q", hdrs.Get("Authorization"))
	}
	okHdrs := mergeSendHeaders(context.Background(), w, generateContentURL, nil, nil, "TIER1")
	if !strings.Contains(okHdrs.Get("Authorization"), "SAPISIDHASH") {
		t.Fatalf("expected SAPISIDHASH for allowed Google RPC URL, got %q", okHdrs.Get("Authorization"))
	}

	_ = inW.Close()
	<-errCh
}

func TestRedactProxyURLAndConnectProbe(t *testing.T) {
	redacted := redactProxyURL("http://alice:s3cr3tPass@127.0.0.1:7890")
	if strings.Contains(redacted, "s3cr3tPass") {
		t.Fatalf("password leaked in redacted proxy URL: %q", redacted)
	}
	if !strings.Contains(redacted, "127.0.0.1:7890") {
		t.Fatalf("host lost in redacted proxy URL: %q", redacted)
	}

	// 1. Plain HTTP web server rejecting CONNECT (405) must NOT pass probeHTTPConnectProxy
	plainLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer plainLn.Close()
	go func() {
		for {
			conn, acceptErr := plainLn.Accept()
			if acceptErr != nil {
				return
			}
			go func(c net.Conn) {
				defer c.Close()
				_, _ = http.ReadRequest(bufio.NewReader(c))
				_, _ = c.Write([]byte("HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n"))
			}(conn)
		}
	}()
	if probeHTTPConnectProxy(context.Background(), plainLn.Addr().String(), "aistudio.google.com:443") {
		t.Fatal("plain HTTP server returning 405 must not be detected as a CONNECT proxy")
	}

	// 2. Real CONNECT proxy returning 200 Connection Established MUST pass
	proxyLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer proxyLn.Close()
	go func() {
		for {
			conn, acceptErr := proxyLn.Accept()
			if acceptErr != nil {
				return
			}
			go func(c net.Conn) {
				defer c.Close()
				req, readErr := http.ReadRequest(bufio.NewReader(c))
				if readErr == nil && req.Method == http.MethodConnect {
					_, _ = c.Write([]byte("HTTP/1.1 200 Connection Established\r\n\r\n"))
				}
			}(conn)
		}
	}()
	if !probeHTTPConnectProxy(context.Background(), proxyLn.Addr().String(), "aistudio.google.com:443") {
		t.Fatal("valid CONNECT proxy returning 200 should pass probeHTTPConnectProxy")
	}
}
