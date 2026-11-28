package main

import (
	"fmt"
	"io"
	"net"
	"net/http"
	"strconv"
	"time"
)

func respond(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet || r.ContentLength != 0 {
		http.NotFound(w, r)
		return
	}

	var body string
	switch {
	case r.URL.Path == "/heartbeat" && r.URL.RawQuery == "":
		body = `{"ok":true}`
	case r.URL.Path == "/io":
		seed, err := strconv.Atoi(r.URL.RawQuery)
		if err != nil || seed < 12345 || seed > 12352 {
			http.Error(w, "invalid seed", http.StatusBadRequest)
			return
		}
		time.Sleep(5 * time.Millisecond)
		body = fmt.Sprintf(`{"checksum":%d}`, (seed*6789+17)%1000003)
	default:
		http.NotFound(w, r)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	io.WriteString(w, body)
}

func main() {
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		panic(err)
	}
	fmt.Printf("ready %d\n", listener.Addr().(*net.TCPAddr).Port)
	server := &http.Server{
		Handler:           http.HandlerFunc(respond),
		ReadHeaderTimeout: 10 * time.Second,
		MaxHeaderBytes:    4096,
	}
	panic(server.Serve(listener))
}
