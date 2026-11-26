package main

import (
	"fmt"
	"io"
	"net"
	"net/http"
	"time"
)

func handleOrder(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost || r.URL.Path != "/orders" || r.URL.RawQuery != "" {
		w.WriteHeader(http.StatusNotFound)
		io.WriteString(w, "not found")
		return
	}
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 300))
	if err != nil {
		w.WriteHeader(http.StatusBadRequest)
		io.WriteString(w, "invalid order")
		return
	}
	parsed, ok := parseOrder(string(body))
	if !ok {
		w.WriteHeader(http.StatusBadRequest)
		io.WriteString(w, "invalid order")
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusCreated)
	io.WriteString(w, formatOrder(parsed))
}

func main() {
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		panic(err)
	}
	fmt.Printf("ready %d\n", listener.Addr().(*net.TCPAddr).Port)
	server := &http.Server{
		Handler:           http.HandlerFunc(handleOrder),
		ReadHeaderTimeout: 10 * time.Second,
		MaxHeaderBytes:    4096,
	}
	if err := server.Serve(listener); err != nil {
		panic(err)
	}
}
