// Dependency-free loopback load generator for the B12 HTTP observability rows.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

type sample struct {
	body     string
	expected string
}

type result struct {
	Requests       int     `json:"requests"`
	Workers        int     `json:"workers"`
	ElapsedNS      int64   `json:"elapsed_ns"`
	P50NS          int64   `json:"p50_ns"`
	P99NS          int64   `json:"p99_ns"`
	P999NS         int64   `json:"p999_ns"`
	MaxNS          int64   `json:"max_ns"`
	Errors         int64   `json:"errors"`
	NewConnections int64   `json:"new_connections"`
	QPS            float64 `json:"qps"`
}

func makeClient(dials *atomic.Int64) (*http.Client, *http.Transport) {
	dialer := &net.Dialer{Timeout: 5 * time.Second}
	transport := &http.Transport{
		DisableKeepAlives:   false,
		DisableCompression:  true,
		MaxIdleConns:        1,
		MaxConnsPerHost:     1,
		MaxIdleConnsPerHost: 1,
		IdleConnTimeout:     30 * time.Second,
		DialContext: func(ctx context.Context, network, address string) (net.Conn, error) {
			dials.Add(1)
			return dialer.DialContext(ctx, network, address)
		},
	}
	return &http.Client{Transport: transport, Timeout: 10 * time.Second}, transport
}

func request(client *http.Client, url, body, expected string, status int) error {
	resp, err := client.Post(url, "application/json", strings.NewReader(body))
	if err != nil {
		return err
	}
	data, err := io.ReadAll(io.LimitReader(resp.Body, 1025))
	closeErr := resp.Body.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	if resp.Proto != "HTTP/1.1" || resp.StatusCode != status || string(data) != expected ||
		resp.Close || status == http.StatusCreated && resp.Header.Get("Content-Type") != "application/json" {
		return fmt.Errorf("unexpected response: %s %d close=%t body=%q", resp.Proto, resp.StatusCode, resp.Close, data)
	}
	return nil
}

func makeSample(i int) sample {
	id, qty, unit := 100000+i, 10+i%9, 10000+i%500
	sku := fmt.Sprintf("sku-%d", i)
	return sample{
		fmt.Sprintf(`{"id":%d,"sku":"%s","qty":%d,"unit":%d}`, id, sku, qty, unit),
		fmt.Sprintf(`{"id":%d,"sku":"%s","total":%d}`, id, sku, qty*unit),
	}
}

func nearestRank(sorted []int64, perThousand int) int64 {
	return sorted[(len(sorted)*perThousand+999)/1000-1]
}

func run(port, workers, requests, warmup int) (result, error) {
	url := fmt.Sprintf("http://127.0.0.1:%d/orders", port)
	var dials atomic.Int64
	probe, probeTransport := makeClient(&dials)
	if err := request(probe, url, `{"id":000000,"sku":"sku-a","qty":10,"unit":10000}`, "invalid order", 400); err != nil {
		probeTransport.CloseIdleConnections()
		return result{}, fmt.Errorf("invalid-order preflight: %w", err)
	}
	probeTransport.CloseIdleConnections()

	fixtures := make([]sample, requests)
	for i := range fixtures {
		fixtures[i] = makeSample(i)
	}
	latencies := make([]int64, requests)
	var warmed, finished, cleaned sync.WaitGroup
	var errorCount atomic.Int64
	firstError := make(chan error, 1)
	recordError := func(err error) {
		errorCount.Add(1)
		select {
		case firstError <- err:
		default:
		}
	}
	warmed.Add(workers)
	finished.Add(workers)
	cleaned.Add(workers)
	startRound := make(chan struct{})
	teardown := make(chan struct{})
	for worker := 0; worker < workers; worker++ {
		go func(worker int) {
			defer cleaned.Done()
			client, transport := makeClient(&dials)
			defer func() {
				<-teardown
				transport.CloseIdleConnections()
			}()
			defer finished.Done()
			for i := 0; i < warmup; i++ {
				data := fixtures[(i*workers+worker)%requests]
				if err := request(client, url, data.body, data.expected, 201); err != nil {
					recordError(fmt.Errorf("warmup: %w", err))
					break
				}
			}
			warmed.Done()
			<-startRound
			if errorCount.Load() != 0 {
				return
			}
			for i := worker; i < requests; i += workers {
				data := fixtures[i]
				start := time.Now()
				err := request(client, url, data.body, data.expected, 201)
				latencies[i] = time.Since(start).Nanoseconds()
				if err != nil {
					recordError(fmt.Errorf("request %d: %w", i, err))
					return
				}
			}
		}(worker)
	}
	warmed.Wait()
	before := dials.Load()
	start := time.Now()
	close(startRound)
	finished.Wait()
	elapsed := time.Since(start)
	close(teardown)
	cleaned.Wait()
	out := result{
		Requests: requests, Workers: workers, ElapsedNS: elapsed.Nanoseconds(),
		Errors: errorCount.Load(), NewConnections: dials.Load() - before,
		QPS: float64(requests) / elapsed.Seconds(),
	}
	if out.Errors != 0 {
		return out, <-firstError
	}
	if out.NewConnections != 0 {
		return out, fmt.Errorf("measured connections: got %d, want 0", out.NewConnections)
	}
	sort.Slice(latencies, func(i, j int) bool { return latencies[i] < latencies[j] })
	out.P50NS = nearestRank(latencies, 500)
	out.P99NS = nearestRank(latencies, 990)
	out.P999NS = nearestRank(latencies, 999)
	out.MaxNS = latencies[len(latencies)-1]
	return out, nil
}

func main() {
	port := flag.Int("port", 0, "loopback server port")
	workers := flag.Int("workers", 32, "simultaneous HTTP/1.1 connections")
	requests := flag.Int("requests", 10000, "measured requests")
	warmup := flag.Int("warmup", 16, "warmup requests per connection")
	flag.Parse()
	if *port < 1 || *port > 65535 || *workers < 1 || *workers > 256 ||
		*requests < *workers || *requests > 900000 || *warmup < 1 {
		fmt.Fprintln(os.Stderr, "invalid load generator parameters")
		os.Exit(2)
	}
	out, err := run(*port, *workers, *requests, *warmup)
	if encodeErr := json.NewEncoder(os.Stdout).Encode(out); encodeErr != nil {
		panic(encodeErr)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
