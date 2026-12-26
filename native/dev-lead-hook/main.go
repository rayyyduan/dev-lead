package main

import (
	"bytes"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"time"
)

// defaultRepoDir can be injected at build time via:
//
//	-ldflags "-s -w -X main.defaultRepoDir=/abs/path/to/dev-lead"
var defaultRepoDir string

const (
	maxStdinBytes        = 4 * 1024 * 1024
	defaultDialTimeout   = 300 * time.Millisecond
	defaultToolIOTimeout = 300 * time.Millisecond
	defaultTurnIOTimeout = 2000 * time.Millisecond
	maxResponseLineBytes = 4 * 1024 * 1024
)

func resolveDevLeadHome() string {
	if envHome := strings.TrimSpace(os.Getenv("DEV_LEAD_HOME")); envHome != "" {
		return expandTilde(envHome)
	}
	if home := strings.TrimSpace(os.Getenv("HOME")); home != "" {
		return filepath.Join(home, ".local", "share", "dev-lead")
	}
	userHome, err := os.UserHomeDir()
	if err != nil || userHome == "" {
		return filepath.Join(".", ".local", "share", "dev-lead")
	}
	return filepath.Join(userHome, ".local", "share", "dev-lead")
}

func expandTilde(p string) string {
	if p == "~" || strings.HasPrefix(p, "~/") || strings.HasPrefix(p, `~\`) {
		home := strings.TrimSpace(os.Getenv("HOME"))
		if home == "" {
			home, _ = os.UserHomeDir()
		}
		if home != "" {
			if p == "~" {
				return home
			}
			return filepath.Join(home, p[2:])
		}
	}
	return p
}

func resolveSocketPath(devLeadHome string) string {
	if envSock := strings.TrimSpace(os.Getenv("DEV_LEAD_SOCKET")); envSock != "" {
		return expandTilde(envSock)
	}
	return filepath.Join(devLeadHome, "dev-lead.sock")
}

func appendJSONString(dst []byte, s string) []byte {
	dst = append(dst, '"')
	for i := 0; i < len(s); i++ {
		c := s[i]
		switch c {
		case '"':
			dst = append(dst, '\\', '"')
		case '\\':
			dst = append(dst, '\\', '\\')
		case '\n':
			dst = append(dst, '\\', 'n')
		case '\r':
			dst = append(dst, '\\', 'r')
		case '\t':
			dst = append(dst, '\\', 't')
		case '\b':
			dst = append(dst, '\\', 'b')
		case '\f':
			dst = append(dst, '\\', 'f')
		default:
			if c < 0x20 {
				const hex = "0123456789abcdef"
				dst = append(dst, '\\', 'u', '0', '0', hex[c>>4], hex[c&0x0f])
			} else {
				dst = append(dst, c)
			}
		}
	}
	dst = append(dst, '"')
	return dst
}

func buildHookRPCRequest(args []string, stdinBytes []byte) []byte {
	buf := make([]byte, 0, len(stdinBytes)+256)
	buf = append(buf, `{"op":"hook","args":[`...)
	for i, a := range args {
		if i > 0 {
			buf = append(buf, ',')
		}
		buf = appendJSONString(buf, a)
	}
	buf = append(buf, ']')

	trimmed := bytes.TrimSpace(stdinBytes)
	if len(trimmed) > 0 {
		if trimmed[0] == '{' && trimmed[len(trimmed)-1] == '}' {
			buf = append(buf, `,"stdin":`...)
			buf = append(buf, trimmed...)
		} else {
			buf = append(buf, `,"raw_stdin":`...)
			buf = appendJSONString(buf, string(stdinBytes))
		}
	}

	buf = append(buf, `,"env":{`...)
	first := true
	for _, kv := range os.Environ() {
		idx := strings.IndexByte(kv, '=')
		if idx <= 0 {
			continue
		}
		k, v := kv[:idx], kv[idx+1:]
		if strings.HasPrefix(k, "DEV_LEAD_") ||
			k == "CODEX_THREAD_ID" ||
			k == "CODEX_HOME" ||
			k == "CLAUDE_CONFIG_DIR" ||
			k == "ANTIGRAVITY_CONFIG_DIR" {
			if !first {
				buf = append(buf, ',')
			}
			first = false
			buf = appendJSONString(buf, k)
			buf = append(buf, ':')
			buf = appendJSONString(buf, v)
		}
	}
	buf = append(buf, "}}\n"...)
	return buf
}

func extractJSONValueAt(data []byte, start int) ([]byte, bool) {
	i := start
	for i < len(data) && (data[i] == ' ' || data[i] == '\t' || data[i] == '\r' || data[i] == '\n') {
		i++
	}
	if i >= len(data) {
		return nil, false
	}
	if data[i] == '{' || data[i] == '[' {
		depth := 0
		inStr := false
		esc := false
		for j := i; j < len(data); j++ {
			c := data[j]
			if inStr {
				if esc {
					esc = false
				} else if c == '\\' {
					esc = true
				} else if c == '"' {
					inStr = false
				}
				continue
			}
			switch c {
			case '"':
				inStr = true
			case '{', '[':
				depth++
			case '}', ']':
				depth--
				if depth == 0 {
					return data[i : j+1], true
				}
			}
		}
		return nil, false
	}
	if data[i] == '"' {
		esc := false
		for j := i + 1; j < len(data); j++ {
			c := data[j]
			if esc {
				esc = false
			} else if c == '\\' {
				esc = true
			} else if c == '"' {
				return data[i : j+1], true
			}
		}
		return nil, false
	}
	j := i
	for j < len(data) && data[j] != ',' && data[j] != '}' && data[j] != ']' && data[j] != ' ' && data[j] != '\t' && data[j] != '\r' && data[j] != '\n' {
		j++
	}
	return data[i:j], j > i
}

func parseHookRPCResponse(line []byte) ([]byte, int, error) {
	trimmed := bytes.TrimSpace(line)
	if len(trimmed) == 0 || trimmed[0] != '{' {
		return nil, 1, errors.New("malformed service response")
	}
	okPos := bytes.Index(trimmed, []byte(`"ok"`))
	if okPos < 0 {
		return nil, 1, errors.New("missing ok field")
	}
	colon := bytes.IndexByte(trimmed[okPos+4:], ':')
	if colon < 0 {
		return nil, 1, errors.New("malformed ok field")
	}
	okVal, hasOk := extractJSONValueAt(trimmed, okPos+4+colon+1)
	if !hasOk || !bytes.Equal(okVal, []byte("true")) {
		return nil, 1, errors.New("service returned ok=false")
	}

	out := []byte("{}")
	if outPos := bytes.Index(trimmed, []byte(`"output"`)); outPos >= 0 {
		if c := bytes.IndexByte(trimmed[outPos+8:], ':'); c >= 0 {
			if val, ok := extractJSONValueAt(trimmed, outPos+8+c+1); ok && len(val) > 0 {
				out = val
			}
		}
	}
	exitCode := 0
	if ecPos := bytes.Index(trimmed, []byte(`"exitCode"`)); ecPos >= 0 {
		if c := bytes.IndexByte(trimmed[ecPos+10:], ':'); c >= 0 {
			if val, ok := extractJSONValueAt(trimmed, ecPos+10+c+1); ok {
				if parsed, err := strconv.Atoi(string(val)); err == nil {
					exitCode = parsed
				}
			}
		}
	}
	return out, exitCode, nil
}

func resolveTimeouts(stdinBytes []byte) (time.Duration, time.Duration) {
	dialTimeout := defaultDialTimeout
	if raw := strings.TrimSpace(os.Getenv("DEV_LEAD_HOOK_DIAL_TIMEOUT_MS")); raw != "" {
		if ms, err := strconv.Atoi(raw); err == nil && ms > 0 {
			dialTimeout = time.Duration(ms) * time.Millisecond
		}
	}
	ioTimeout := defaultTurnIOTimeout
	if bytes.Contains(stdinBytes, []byte("PreToolUse")) || bytes.Contains(stdinBytes, []byte("preToolUse")) {
		ioTimeout = defaultToolIOTimeout
	}
	if raw := strings.TrimSpace(os.Getenv("DEV_LEAD_HOOK_TIMEOUT_MS")); raw != "" {
		if ms, err := strconv.Atoi(raw); err == nil && ms > 0 {
			ioTimeout = time.Duration(ms) * time.Millisecond
		}
	}
	return dialTimeout, ioTimeout
}

func callUDSHook(sockPath string, args []string, stdinBytes []byte) ([]byte, int, error) {
	dialTimeout, ioTimeout := resolveTimeouts(stdinBytes)
	reqBytes := buildHookRPCRequest(args, stdinBytes)
	line, err := dialAndRoundTripUnix(sockPath, reqBytes, dialTimeout, ioTimeout)
	if err != nil {
		return nil, 1, err
	}
	return parseHookRPCResponse(line)
}

func readMetaRepoDir(metaPath string) string {
	raw, err := os.ReadFile(metaPath)
	if err != nil {
		return ""
	}
	idx := bytes.Index(raw, []byte(`"repoDir"`))
	if idx < 0 {
		return ""
	}
	c := bytes.IndexByte(raw[idx+9:], ':')
	if c < 0 {
		return ""
	}
	val, ok := extractJSONValueAt(raw, idx+9+c+1)
	if !ok || len(val) < 2 || val[0] != '"' {
		return ""
	}
	unq, err := strconv.Unquote(string(val))
	if err != nil {
		return ""
	}
	return strings.TrimSpace(unq)
}

func locatePythonHookScript(devLeadHome string) string {
	candidates := make([]string, 0, 6)
	if p := strings.TrimSpace(os.Getenv("DEV_LEAD_HOOK_PY")); p != "" {
		candidates = append(candidates, expandTilde(p))
	}
	if repo := strings.TrimSpace(os.Getenv("DEV_LEAD_REPO_DIR")); repo != "" {
		candidates = append(candidates, filepath.Join(expandTilde(repo), "hooks", "dev-lead-hook.py"))
	}
	if strings.TrimSpace(defaultRepoDir) != "" {
		candidates = append(candidates, filepath.Join(defaultRepoDir, "hooks", "dev-lead-hook.py"))
	}
	if metaRepo := readMetaRepoDir(filepath.Join(devLeadHome, ".install-meta.json")); metaRepo != "" {
		candidates = append(candidates, filepath.Join(metaRepo, "hooks", "dev-lead-hook.py"))
	}
	if exe, err := os.Executable(); err == nil && exe != "" {
		if resolved, err := filepath.EvalSymlinks(exe); err == nil {
			exe = resolved
		}
		dir := filepath.Dir(exe)
		candidates = append(
			candidates,
			filepath.Join(dir, "hooks", "dev-lead-hook.py"),
			filepath.Join(dir, "..", "hooks", "dev-lead-hook.py"),
			filepath.Join(dir, "..", "..", "hooks", "dev-lead-hook.py"),
		)
	}
	for _, cand := range candidates {
		if info, err := os.Stat(cand); err == nil && !info.IsDir() {
			return cand
		}
	}
	return ""
}

func resolvePythonBinary() string {
	if py := strings.TrimSpace(os.Getenv("DEV_LEAD_PYTHON")); py != "" {
		return py
	}
	if runtime.GOOS == "windows" {
		return "python"
	}
	return "python3"
}

func runPythonFallback(args []string, stdinBytes []byte, devLeadHome string, stdout io.Writer, stderr io.Writer, allowDirectExec bool) int {
	hookScript := locatePythonHookScript(devLeadHome)
	if hookScript == "" {
		_, _ = io.WriteString(stdout, "{}\n")
		return 0
	}
	pyBin := resolvePythonBinary()
	argv := make([]string, 0, len(args)+2)
	argv = append(argv, hookScript)
	argv = append(argv, args...)

	if allowDirectExec && runtime.GOOS != "windows" && stdinBytes == nil {
		if pyPath, err := exec.LookPath(pyBin); err == nil {
			execArgv := append([]string{pyPath}, argv...)
			if err := execDirectUnix(pyPath, execArgv, os.Environ()); err == nil {
				return 0
			}
		}
	}

	cmd := exec.Command(pyBin, argv...)
	if stdinBytes != nil {
		cmd.Stdin = bytes.NewReader(stdinBytes)
	} else {
		cmd.Stdin = os.Stdin
	}
	cmd.Stdout = stdout
	cmd.Stderr = stderr
	cmd.Env = os.Environ()
	if err := cmd.Run(); err != nil {
		var exitErr *exec.ExitError
		if errors.As(err, &exitErr) {
			return exitErr.ExitCode()
		}
		_, _ = io.WriteString(stdout, "{}\n")
		return 0
	}
	return 0
}

func run(args []string, stdin io.Reader, stdout io.Writer, stderr io.Writer, allowDirectExec bool) int {
	devLeadHome := resolveDevLeadHome()
	sockPath := resolveSocketPath(devLeadHome)

	disableUDS := strings.TrimSpace(os.Getenv("DEV_LEAD_DISABLE_UDS")) == "1"
	socketPresent := false
	if !disableUDS && runtime.GOOS != "windows" && sockPath != "" {
		if _, err := os.Stat(sockPath); err == nil {
			socketPresent = true
		}
	}

	if !socketPresent {
		if allowDirectExec && stdin == os.Stdin {
			return runPythonFallback(args, nil, devLeadHome, stdout, stderr, true)
		}
		stdinBytes, _ := io.ReadAll(io.LimitReader(stdin, maxStdinBytes))
		return runPythonFallback(args, stdinBytes, devLeadHome, stdout, stderr, false)
	}

	stdinBytes, err := io.ReadAll(io.LimitReader(stdin, maxStdinBytes))
	if err != nil || len(bytes.TrimSpace(stdinBytes)) == 0 {
		_, _ = io.WriteString(stdout, "{}\n")
		return 0
	}

	out, exitCode, err := callUDSHook(sockPath, args, stdinBytes)
	if err == nil {
		_, _ = stdout.Write(out)
		_, _ = stdout.Write([]byte{'\n'})
		return exitCode
	}

	return runPythonFallback(args, stdinBytes, devLeadHome, stdout, stderr, false)
}

func main() {
	os.Exit(run(os.Args[1:], os.Stdin, os.Stdout, os.Stderr, true))
}
