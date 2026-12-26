//go:build windows

package main

import (
	"errors"
	"time"
)

func dialAndRoundTripUnix(_ string, _ []byte, _ time.Duration, _ time.Duration) ([]byte, error) {
	return nil, errors.New("unix domain sockets disabled on windows")
}

func execDirectUnix(_ string, _ []string, _ []string) error {
	return errors.New("direct exec unsupported on windows")
}
