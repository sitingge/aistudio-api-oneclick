package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"runtime/debug"
	"sync"
	"sync/atomic"
	"time"
)

type ipcRequest struct {
	ID     uint64          `json:"id"`
	Method string          `json:"method"`
	Params json.RawMessage `json:"params,omitempty"`
}

type ipcResponse struct {
	ID        uint64            `json:"id"`
	Event     string            `json:"event,omitempty"`
	OK        bool              `json:"ok"`
	Engine    string            `json:"engine,omitempty"`
	Workers   int               `json:"workers,omitempty"`
	Proof     string            `json:"proof,omitempty"`
	Digest    string            `json:"digest,omitempty"`
	PoolState string            `json:"poolState,omitempty"`
	Headers   map[string]string `json:"headers,omitempty"`
	SetCookie []string          `json:"setCookie,omitempty"`
	Status    int               `json:"status,omitempty"`
	Body      string            `json:"body,omitempty"`
	Data      string            `json:"data,omitempty"`
	Encoding  string            `json:"encoding,omitempty"`
	Error     string            `json:"error,omitempty"`
}

const (
	maxIPCLineBytes  = 64 << 20 // 64 MiB
	maxIPCConcurrent = 64
)

var (
	maxIPCQueued      = 64
	maxIPCQueuedBytes = int64(128 << 20) // 128 MiB
)

func isStreamingRPCRequest(req ipcRequest) bool {
	if req.Method != "rpc.send" || len(req.Params) == 0 {
		return false
	}
	var probe struct {
		Stream bool `json:"stream"`
	}
	return json.Unmarshal(req.Params, &probe) == nil && probe.Stream
}

var errIPCLineTooLong = errors.New("IPC request line exceeded maximum length")

// readBoundedLine reads one '\n'-terminated line up to maxBytes.
// When a line exceeds maxBytes, it drains up to the next '\n' (or EOF),
// returns the leading prefix (for optional request ID correlation), and errIPCLineTooLong.
func readBoundedLine(reader *bufio.Reader, maxBytes int) ([]byte, error) {
	var buf []byte
	for {
		frag, err := reader.ReadSlice('\n')
		if len(buf)+len(frag) > maxBytes {
			prefix := make([]byte, 0, 256)
			if len(buf) > 0 {
				n := min(len(buf), 256)
				prefix = append(prefix, buf[:n]...)
			}
			if len(prefix) < 256 && len(frag) > 0 {
				n := min(len(frag), 256-len(prefix))
				prefix = append(prefix, frag[:n]...)
			}
			for errors.Is(err, bufio.ErrBufferFull) {
				_, err = reader.ReadSlice('\n')
			}
			if err != nil && !errors.Is(err, io.EOF) {
				return nil, err
			}
			return prefix, errIPCLineTooLong
		}
		buf = append(buf, frag...)
		if !errors.Is(err, bufio.ErrBufferFull) {
			return buf, err
		}
	}
}

func serveIPC(ctx context.Context, in io.Reader, out io.Writer, pool *WorkerPool) error {
	ipcCtx, cancel := context.WithCancel(ctx)
	defer cancel()

	var writeMu sync.Mutex
	var firstWriteErr error
	writeLine := func(resp ipcResponse) error {
		payload, err := json.Marshal(resp)
		if err != nil {
			return err
		}
		payload = append(payload, '\n')
		writeMu.Lock()
		_, err = out.Write(payload)
		if err != nil && firstWriteErr == nil {
			firstWriteErr = err
		}
		writeMu.Unlock()
		if err != nil {
			slog.Warn("IPC 响应写入失败，中止会话", "id", resp.ID, "event", resp.Event, "error", err)
			cancel()
		}
		return err
	}

	var inflightMu sync.Mutex
	inflightCancels := make(map[uint64]context.CancelFunc)
	registerCancel := func(id uint64, cancelFn context.CancelFunc) {
		inflightMu.Lock()
		inflightCancels[id] = cancelFn
		inflightMu.Unlock()
	}
	unregisterCancel := func(id uint64) {
		inflightMu.Lock()
		delete(inflightCancels, id)
		inflightMu.Unlock()
	}
	cancelTarget := func(id uint64) bool {
		inflightMu.Lock()
		fn, ok := inflightCancels[id]
		inflightMu.Unlock()
		if ok && fn != nil {
			fn()
			return true
		}
		return false
	}

	if err := writeLine(ipcResponse{
		ID:     0,
		Event:  "ready",
		OK:     true,
		Engine: engineName,
	}); err != nil {
		return err
	}

	reader := bufio.NewReaderSize(in, 64*1024)
	sem := make(chan struct{}, maxIPCConcurrent)
	queueCap := maxIPCQueued
	if queueCap < 1 {
		queueCap = 1
	}
	queueSem := make(chan struct{}, queueCap)
	var queuedBytes atomic.Int64
	var wg sync.WaitGroup
	var loopErr error

	type readLineResult struct {
		line []byte
		err  error
	}
	lineCh := make(chan readLineResult, 1)
	go func() {
		defer close(lineCh)
		for {
			line, readErr := readBoundedLine(reader, maxIPCLineBytes)
			select {
			case lineCh <- readLineResult{line: line, err: readErr}:
			case <-ipcCtx.Done():
				return
			}
			if readErr != nil && !errors.Is(readErr, errIPCLineTooLong) {
				return
			}
		}
	}()

loop:
	for {
		var line []byte
		var err error
		select {
		case <-ipcCtx.Done():
			writeMu.Lock()
			wErr := firstWriteErr
			writeMu.Unlock()
			if loopErr == nil {
				if wErr != nil {
					loopErr = wErr
				} else {
					loopErr = ctx.Err()
				}
			}
			break loop
		case res, ok := <-lineCh:
			if !ok {
				break loop
			}
			line, err = res.line, res.err
		}

		if errors.Is(err, errIPCLineTooLong) {
			var parsedID uint64
			if idIdx := bytes.Index(line, []byte(`"id"`)); idIdx >= 0 {
				rest := bytes.TrimSpace(line[idIdx+4:])
				if bytes.HasPrefix(rest, []byte(":")) {
					rest = bytes.TrimSpace(rest[1:])
					var digits []byte
					for _, b := range rest {
						if b >= '0' && b <= '9' {
							digits = append(digits, b)
						} else {
							break
						}
					}
					if len(digits) > 0 {
						_ = json.Unmarshal(digits, &parsedID)
					}
				}
			}
			slog.Warn("IPC 请求行超过长度限制，已丢弃", "id", parsedID, "max_bytes", maxIPCLineBytes)
			if writeErr := writeLine(ipcResponse{
				ID:    parsedID,
				OK:    false,
				Error: errIPCLineTooLong.Error(),
			}); writeErr != nil {
				loopErr = writeErr
				break loop
			}
			continue
		}
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) > 0 {
			var req ipcRequest
			if unmarshalErr := json.Unmarshal(trimmed, &req); unmarshalErr != nil {
				if writeErr := writeLine(ipcResponse{
					OK:    false,
					Error: "invalid IPC JSON request: " + unmarshalErr.Error(),
				}); writeErr != nil {
					loopErr = writeErr
					break loop
				}
			} else if req.Method == "shutdown" {
				if writeErr := writeLine(ipcResponse{
					ID:     req.ID,
					OK:     true,
					Engine: engineName,
				}); writeErr != nil {
					loopErr = writeErr
				}
				cancel()
				break loop
			} else if req.Method == "health" {
				if ipcCtx.Err() == nil {
					if writeErr := writeLine(ipcResponse{
						ID:      req.ID,
						OK:      true,
						Engine:  engineName,
						Workers: pool.ActiveCount(),
					}); writeErr != nil {
						loopErr = writeErr
						break loop
					}
				}
			} else if req.Method == "rpc.cancel" {
				var cancelReq CancelRequest
				var writeErr error
				if paramErr := json.Unmarshal(req.Params, &cancelReq); paramErr != nil {
					writeErr = writeLine(ipcResponse{ID: req.ID, OK: false, Error: "invalid cancel params: " + paramErr.Error()})
				} else {
					writeErr = writeLine(ipcResponse{ID: req.ID, OK: cancelTarget(cancelReq.TargetID)})
				}
				if writeErr != nil {
					loopErr = writeErr
					break loop
				}
			} else {
				acquiredImmediate := false
				select {
				case sem <- struct{}{}:
					acquiredImmediate = true
				default:
				}
				var reservedQueueBytes int64
				reservedQueueSlot := false
				if !acquiredImmediate {
					select {
					case queueSem <- struct{}{}:
						reservedQueueSlot = true
					default:
					}
					if reservedQueueSlot {
						reservedQueueBytes = int64(len(req.Params))
						if maxIPCQueuedBytes > 0 && queuedBytes.Add(reservedQueueBytes) > maxIPCQueuedBytes {
							queuedBytes.Add(-reservedQueueBytes)
							<-queueSem
							reservedQueueSlot = false
						}
					}
					if !reservedQueueSlot {
						resp := ipcResponse{
							ID:    req.ID,
							OK:    false,
							Error: "IPC request queue overloaded",
						}
						if isStreamingRPCRequest(req) {
							resp.Event = "error"
						}
						if writeErr := writeLine(resp); writeErr != nil {
							loopErr = writeErr
							break loop
						}
						continue
					}
				}

				reqCtx, reqCancel := context.WithCancel(ipcCtx)
				registerCancel(req.ID, reqCancel)

				wg.Add(1)
				go func(r ipcRequest, hasSem bool, qBytes int64) {
					defer wg.Done()
					defer func() {
						unregisterCancel(r.ID)
						reqCancel()
					}()
					queueReleased := hasSem
					releaseQueue := func() {
						if !queueReleased {
							queueReleased = true
							if qBytes > 0 {
								queuedBytes.Add(-qBytes)
							}
							<-queueSem
						}
					}
					defer releaseQueue()
					defer func() {
						if rec := recover(); rec != nil {
							slog.Error("IPC 请求处理发生未捕获 Panic", "id", r.ID, "method", r.Method, "panic", rec, "stack", string(debug.Stack()))
							if ipcCtx.Err() == nil {
								resp := ipcResponse{
									ID:    r.ID,
									OK:    false,
									Error: fmt.Sprintf("internal signer panic: %v", rec),
								}
								if isStreamingRPCRequest(r) {
									resp.Event = "error"
								}
								_ = writeLine(resp)
							}
						}
					}()

					if !hasSem {
						select {
						case sem <- struct{}{}:
							releaseQueue()
							defer func() { <-sem }()
						case <-reqCtx.Done():
							releaseQueue()
							if ipcCtx.Err() == nil {
								resp := ipcResponse{
									ID:    r.ID,
									OK:    false,
									Error: "request cancelled while waiting for IPC concurrency slot",
								}
								if isStreamingRPCRequest(r) {
									resp.Event = "error"
								}
								_ = writeLine(resp)
							}
							return
						}
					} else {
						defer func() { <-sem }()
					}

					if reqCtx.Err() != nil {
						if ipcCtx.Err() == nil {
							resp := ipcResponse{
								ID:    r.ID,
								OK:    false,
								Error: "request cancelled",
							}
							if isStreamingRPCRequest(r) {
								resp.Event = "error"
							}
							_ = writeLine(resp)
						}
						return
					}

					switch r.Method {
					case "proof.mint":
						var mintReq MintRequest
						var resp ipcResponse
						if len(r.Params) == 0 {
							resp = ipcResponse{ID: r.ID, OK: false, Error: "params are required"}
						} else if paramErr := json.Unmarshal(r.Params, &mintReq); paramErr != nil {
							resp = ipcResponse{ID: r.ID, OK: false, Error: "invalid mint params: " + paramErr.Error()}
						} else {
							resp = handleMintProof(reqCtx, pool, mintReq)
							resp.ID = r.ID
						}
						if ipcCtx.Err() == nil {
							_ = writeLine(resp)
						}
					case "rpc.send":
						var sendReq SendRequest
						if len(r.Params) == 0 {
							if ipcCtx.Err() == nil {
								_ = writeLine(ipcResponse{ID: r.ID, OK: false, Error: "params are required"})
							}
						} else if paramErr := json.Unmarshal(r.Params, &sendReq); paramErr != nil {
							if ipcCtx.Err() == nil {
								_ = writeLine(ipcResponse{ID: r.ID, OK: false, Error: "invalid send params: " + paramErr.Error()})
							}
						} else {
							handleSendRPC(reqCtx, r.ID, pool, sendReq, writeLine)
						}
					default:
						if ipcCtx.Err() == nil {
							_ = writeLine(ipcResponse{
								ID:    r.ID,
								OK:    false,
								Error: "unknown IPC method: " + r.Method,
							})
						}
					}
				}(req, acquiredImmediate, reservedQueueBytes)
			}
		}

		if err != nil {
			if !errors.Is(err, io.EOF) {
				loopErr = err
			}
			break loop
		}
	}

	cancel()
	done := make(chan struct{})
	go func() {
		wg.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
	}
	pool.CloseAll()
	return loopErr
}
