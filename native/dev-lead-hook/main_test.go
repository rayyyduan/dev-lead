package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestUDSFastPathRoundTrip(t *testing.T) {
	tmpDir := t.TempDir()
	sockPath := filepath.Join(tmpDir, "dev-lead.sock")
	ln, err := net.Listen("unix", sockPath)
	if err != nil {
		t.Fatalf("listen unix failed: %v", err)
	}
	defer ln.Close()

	var captured struct {
		Op   string            `json:"op"`
		Args []string          `json:"args"`
		Env  map[string]string `json:"env"`
	}
	done := make(chan error, 1)
	go func() {
		conn, err := ln.Accept()
		if err != nil {
			done <- err
			return
		}
		defer conn.Close()
		line, err := bufio.NewReader(conn).ReadBytes('\n')
		if err != nil {
			done <- err
			return
		}
		if err := json.Unmarshal(bytes.TrimSpace(line), &captured); err != nil {
			done <- err
			return
		}
		resp := map[string]any{
			"ok":       true,
			"output":   map[string]any{"decision": "deny", "reason": "blocked-by-uds"},
			"exitCode": 0,
		}
		raw, _ := json.Marshal(resp)
		_, err = conn.Write(append(raw, '\n'))
		done <- err
	}()

	t.Setenv("DEV_LEAD_HOME", tmpDir)
	t.Setenv("DEV_LEAD_SOCKET", sockPath)
	t.Setenv("DEV_LEAD_GATE_STRICT", "1")

	payload := `{"hookEventName":"PreToolUse","conversationId":"conv-1","toolCall":{"name":"write_file"}}`
	var stdout, stderr bytes.Buffer
	code := run([]string{"--harness", "antigravity"}, strings.NewReader(payload), &stdout, &stderr, false)
	if err := <-done; err != nil {
		t.Fatalf("mock UDS server failed: %v", err)
	}
	if code != 0 {
		t.Fatalf("expected exit 0, got %d (stderr=%s)", code, stderr.String())
	}
	if captured.Op != "hook" {
		t.Fatalf("expected op=hook, got %q", captured.Op)
	}
	if len(captured.Args) != 2 || captured.Args[0] != "--harness" || captured.Args[1] != "antigravity" {
		t.Fatalf("unexpected args: %#v", captured.Args)
	}
	if captured.Env["DEV_LEAD_GATE_STRICT"] != "1" {
		t.Fatalf("expected forwarded DEV_LEAD_GATE_STRICT=1, got %#v", captured.Env)
	}
	var out map[string]any
	if err := json.Unmarshal(bytes.TrimSpace(stdout.Bytes()), &out); err != nil {
		t.Fatalf("invalid stdout json %q: %v", stdout.String(), err)
	}
	if out["decision"] != "deny" || out["reason"] != "blocked-by-uds" {
		t.Fatalf("unexpected stdout payload: %#v", out)
	}
}

func TestFallbackToPythonWhenSocketMissingOrDead(t *testing.T) {
	tmpDir := t.TempDir()
	mockHook := filepath.Join(tmpDir, "dev-lead-hook.py")
	script := `#!/usr/bin/env python3
import json, sys
data = json.loads(sys.stdin.read())
print(json.dumps({"fallback": True, "args": sys.argv[1:], "ev": data.get("hookEventName")}))
`
	if err := os.WriteFile(mockHook, []byte(script), 0o700); err != nil {
		t.Fatalf("write mock hook: %v", err)
	}

	t.Setenv("DEV_LEAD_HOME", tmpDir)
	t.Setenv("DEV_LEAD_HOOK_PY", mockHook)
	t.Setenv("DEV_LEAD_SOCKET", filepath.Join(tmpDir, "missing.sock"))

	payload := `{"hookEventName":"PreToolUse","conversationId":"conv-2"}`
	var stdout, stderr bytes.Buffer
	code := run([]string{"--harness", "claude"}, strings.NewReader(payload), &stdout, &stderr, false)
	if code != 0 {
		t.Fatalf("expected exit 0, got %d (stderr=%s)", code, stderr.String())
	}
	var out map[string]any
	if err := json.Unmarshal(bytes.TrimSpace(stdout.Bytes()), &out); err != nil {
		t.Fatalf("invalid fallback json %q: %v", stdout.String(), err)
	}
	if out["fallback"] != true || out["ev"] != "PreToolUse" {
		t.Fatalf("unexpected fallback output: %#v", out)
	}

	// Now create a stale regular file at socket path so dial fails and verify fallback still succeeds.
	staleSock := filepath.Join(tmpDir, "stale.sock")
	if err := os.WriteFile(staleSock, []byte("not-a-socket"), 0o600); err != nil {
		t.Fatalf("write stale sock: %v", err)
	}
	t.Setenv("DEV_LEAD_SOCKET", staleSock)
	stdout.Reset()
	stderr.Reset()
	code = run([]string{"--harness", "codex"}, strings.NewReader(payload), &stdout, &stderr, false)
	if code != 0 {
		t.Fatalf("expected exit 0 on stale socket fallback, got %d", code)
	}
	out = nil
	if err := json.Unmarshal(bytes.TrimSpace(stdout.Bytes()), &out); err != nil {
		t.Fatalf("invalid stale fallback json %q: %v", stdout.String(), err)
	}
	if out["fallback"] != true {
		t.Fatalf("expected fallback=true on stale socket, got %#v", out)
	}
}
