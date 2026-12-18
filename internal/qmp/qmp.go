// Package qmp is a minimal QEMU QMP (JSON over unix socket) client.
package qmp

import (
	"bufio"
	"encoding/json"
	"fmt"
	"net"
	"sync"
	"time"
)

// Client is a connected QMP session.
type Client struct {
	mu   sync.Mutex
	conn net.Conn
	rd   *bufio.Reader
}

// Dial waits for the QMP unix socket and performs the capabilities handshake.
func Dial(path string, timeout time.Duration) (*Client, error) {
	deadline := time.Now().Add(timeout)
	var lastErr error
	for time.Now().Before(deadline) {
		c, err := net.DialTimeout("unix", path, 2*time.Second)
		if err != nil {
			lastErr = err
			time.Sleep(200 * time.Millisecond)
			continue
		}
		cl := &Client{conn: c, rd: bufio.NewReader(c)}
		// greeting
		if _, err := cl.readLine(); err != nil {
			_ = c.Close()
			lastErr = err
			continue
		}
		if _, err := cl.Execute("qmp_capabilities", nil); err != nil {
			_ = c.Close()
			lastErr = err
			continue
		}
		return cl, nil
	}
	return nil, fmt.Errorf("qmp socket %s never appeared: %v", path, lastErr)
}

func (c *Client) readLine() (map[string]any, error) {
	for {
		line, err := c.rd.ReadBytes('\n')
		if err != nil {
			return nil, err
		}
		var msg map[string]any
		if err := json.Unmarshal(line, &msg); err != nil {
			continue
		}
		if _, isEvent := msg["event"]; isEvent {
			if _, hasRet := msg["return"]; !hasRet {
				continue
			}
		}
		return msg, nil
	}
}

// Execute sends one QMP command and returns its "return" value as JSON text.
func (c *Client) Execute(cmd string, args map[string]any) (json.RawMessage, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	req := map[string]any{"execute": cmd}
	if args != nil {
		req["arguments"] = args
	}
	b, _ := json.Marshal(req)
	if _, err := c.conn.Write(append(b, '\n')); err != nil {
		return nil, err
	}
	msg, err := c.readLine()
	if err != nil {
		return nil, err
	}
	if e, ok := msg["error"]; ok {
		eb, _ := json.Marshal(e)
		return nil, fmt.Errorf("qmp %s: %s", cmd, string(eb))
	}
	rb, _ := json.Marshal(msg["return"])
	return rb, nil
}

// Close closes the QMP socket.
func (c *Client) Close() { _ = c.conn.Close() }
