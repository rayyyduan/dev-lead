//go:build !windows

package main

import (
	"errors"
	"syscall"
	"time"
)

func dialAndRoundTripUnix(sockPath string, reqBytes []byte, dialTimeout time.Duration, ioTimeout time.Duration) ([]byte, error) {
	fd, err := syscall.Socket(syscall.AF_UNIX, syscall.SOCK_STREAM, 0)
	if err != nil {
		return nil, err
	}
	defer syscall.Close(fd)

	tv := syscall.NsecToTimeval(ioTimeout.Nanoseconds())
	if tv.Sec == 0 && tv.Usec == 0 {
		tv.Usec = 1000
	}
	_ = syscall.SetsockoptTimeval(fd, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &tv)
	sndTv := syscall.NsecToTimeval(dialTimeout.Nanoseconds())
	if sndTv.Sec == 0 && sndTv.Usec == 0 {
		sndTv.Usec = 1000
	}
	_ = syscall.SetsockoptTimeval(fd, syscall.SOL_SOCKET, syscall.SO_SNDTIMEO, &sndTv)

	if err := syscall.Connect(fd, &syscall.SockaddrUnix{Name: sockPath}); err != nil {
		return nil, err
	}

	written := 0
	for written < len(reqBytes) {
		n, err := syscall.Write(fd, reqBytes[written:])
		if err != nil {
			if err == syscall.EINTR {
				continue
			}
			return nil, err
		}
		if n <= 0 {
			return nil, errors.New("short write to dev-lead.sock")
		}
		written += n
	}

	out := make([]byte, 0, 512)
	var chunk [4096]byte
	for len(out) < maxResponseLineBytes {
		n, err := syscall.Read(fd, chunk[:])
		if n > 0 {
			for i := 0; i < n; i++ {
				if chunk[i] == '\n' {
					out = append(out, chunk[:i]...)
					return out, nil
				}
			}
			out = append(out, chunk[:n]...)
		}
		if err != nil {
			if err == syscall.EINTR {
				continue
			}
			return nil, err
		}
		if n == 0 {
			break
		}
	}
	if len(out) == 0 {
		return nil, errors.New("empty response from dev-lead-service")
	}
	return out, nil
}

func execDirectUnix(pyPath string, argv []string, env []string) error {
	return syscall.Exec(pyPath, argv, env)
}
