package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"sync"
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
	writeLine := func(resp ipcResponse) error {
		payload, err := json.Marshal(resp)
		if err != nil {
			return err
		}
		payload = append(payload, '\n')
		writeMu.Lock()
		_, err = out.Write(payload)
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
	var wg sync.WaitGroup
	var loopErr error

	for {
		line, err := readBoundedLine(reader, maxIPCLineBytes)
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
				break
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
					break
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
				break
			} else if req.Method == "health" {
				if ipcCtx.Err() == nil {
					if writeErr := writeLine(ipcResponse{
						ID:      req.ID,
						OK:      true,
						Engine:  engineName,
						Workers: pool.ActiveCount(),
					}); writeErr != nil {
						loopErr = writeErr
						break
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
					break
				}
			} else {
				wg.Add(1)
				go func(r ipcRequest) {
					defer wg.Done()
					waitCtx, waitCancel := context.WithCancel(ipcCtx)
					registerCancel(r.ID, waitCancel)
					select {
					case sem <- struct{}{}:
						unregisterCancel(r.ID)
						waitCancel()
						defer func() { <-sem }()
					case <-waitCtx.Done():
						unregisterCancel(r.ID)
						waitCancel()
						if ipcCtx.Err() == nil {
							_ = writeLine(ipcResponse{
								ID:    r.ID,
								Event: "error",
								OK:    false,
								Error: "request cancelled while waiting for IPC concurrency slot",
							})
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
							resp = handleMintProof(ipcCtx, pool, mintReq)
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
							handleSendRPC(ipcCtx, r.ID, pool, sendReq, writeLine, registerCancel, unregisterCancel)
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
				}(req)
			}
		}

		if err != nil {
			if !errors.Is(err, io.EOF) {
				loopErr = err
			}
			break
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
